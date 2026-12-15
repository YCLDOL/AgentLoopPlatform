"""三 Agent 闭环平台 - 原生桌面界面（PyQt5 + PyQt-Fluent-Widgets）

调度台布局：左侧深色边栏（三工位流水线 + 任务列表 + 设置），
右侧主区（顶部工位 pill 下拉一键换人、中间对话式日志流、底部圆角输入框）。
纯原生控件，无网页/HTML。打包：build.bat（PyInstaller --onefile --windowed）。
"""
from datetime import datetime, timezone
from functools import lru_cache
import faulthandler
import json
import os
import threading
import traceback
import re
from pathlib import Path
import sys

from PyQt5.QtCore import (QEasingCurve, QEvent, QObject, QPropertyAnimation,
                          Qt, QThread, QTimer, pyqtSignal)
from PyQt5.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter
from PyQt5.QtWidgets import (
    QAction, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
    QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QInputDialog,
    QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QSplitterHandle, QSpinBox, QStackedWidget, QTabWidget, QTextEdit,
    QVBoxLayout, QWidget,
)

# ---- PyQt-Fluent-Widgets（可选依赖）----
# 装了就用 Fluent 组件（悬停/按压动画、平滑滚动、动画进度条）；
# 没装或导入失败时全部回退原生 Qt 控件，界面照常启动，绝不因 UI 库砖掉。
try:
    from qfluentwidgets import (CardWidget, ComboBox, LineEdit, ListWidget,
                                PrimaryPushButton, ProgressBar, PushButton,
                                RoundMenu, ScrollArea, SegmentedWidget,
                                SwitchButton, TextEdit, Theme, setTheme,
                                setThemeColor)
    FLUENT = True
except Exception:  # noqa: BLE001 - UI 库缺失/损坏都回退原生控件
    FLUENT = False


# ---- 全局崩溃日志（防御：异常写 crash.log + 弹窗，不静默退出）----
_crash_log_file = None      # faulthandler 持有，防 GC 关闭
_crash_dialog_shown = False


def _app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def log_crash(exc_type, exc, tb, context=""):
    """把异常追加写到 exe 同目录 crash.log；本身绝不抛。"""
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        head = f"[{stamp}]" + (f" {context}" if context else "") + "\n"
        body = "".join(traceback.format_exception(exc_type, exc, tb))
        with open(_app_dir() / "crash.log", "a", encoding="utf-8") as fh:
            fh.write(head + body + "\n")
    except Exception:  # noqa: BLE001 - 日志失败不能再引发崩溃
        pass


def _crash_excepthook(exc_type, exc, tb):
    global _crash_dialog_shown
    try:
        log_crash(exc_type, exc, tb, "unhandled")
        if not _crash_dialog_shown and QApplication.instance() is not None:
            _crash_dialog_shown = True
            QMessageBox.critical(
                None, "程序出错",
                f"{exc_type.__name__}: {exc}\n\n"
                f"详情已写入 {_app_dir() / 'crash.log'}")
            _crash_dialog_shown = False
    except Exception:  # noqa: BLE001 - hook 本身不能再抛
        pass


def install_crash_handlers():
    """sys/threading excepthook + faulthandler（原生崩溃也留痕）。"""
    global _crash_log_file
    sys.excepthook = _crash_excepthook
    try:
        threading.excepthook = lambda args: log_crash(
            args.exc_type, args.exc_value, args.exc_traceback, "thread")
    except Exception:  # noqa: BLE001
        pass
    try:
        _crash_log_file = open(_app_dir() / "crash.log", "a",
                               encoding="utf-8")
        faulthandler.enable(file=_crash_log_file)
    except Exception:  # noqa: BLE001 - 打不开日志不挡启动
        pass


class FButton(PushButton if FLUENT else QPushButton):
    """普通按钮：Fluent PushButton / 原生 QPushButton，构造签名一致。

    Fluent 版自带浅色绘制忽略应用 QSS，故组件级锁定当前主题面 +
    10px 圆角；objectName 变体一并写全，避免组件样式盖掉应用级变体。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                # 次要按钮减法：默认透明无边框，hover 才浮现柔和底+发丝线
                f"PushButton {{ background: transparent; color: {TEXT}; "
                "border: 1px solid transparent; border-radius: 10px; "
                "padding: 6px 12px; outline: none; }"
                f"PushButton:hover {{ background: {MUTED}; "
                f"border-color: {HAIRLINE}; }}"
                f"PushButton:pressed {{ background: {SECONDARY}; }}"
                f"PushButton:focus {{ border: 1px solid {ACCENT}; outline: none; }}"
                f"PushButton:disabled {{ color: {GRAY}; background: transparent; }}"
                "PushButton#settingsBtn { text-align: left; padding: 8px 12px; }"
                f"PushButton#dangerBtn {{ background: {DANGER_BG}; color: {ON_ACCENT}; "
                f"font-weight: bold; border-color: {DANGER_BORDER}; padding: 6px 14px; }}"
                f"PushButton#dangerBtn:hover {{ background: {DANGER_HOVER}; }}"
                f"PushButton#dangerBtn:pressed {{ background: {DANGER_PRESSED}; }}"
                f"PushButton#secondaryActionBtn {{ background: {PRIMARY_SURFACE}; "
                "font-weight: bold; padding: 6px 14px; }"
                f"PushButton#sendBtn {{ background: {ACCENT_STRONG}; color: {ON_ACCENT}; "
                f"border-color: {ACCENT}; font-weight: bold; padding: 6px 16px; }}"
                f"PushButton#sendBtn:hover {{ background: {ACCENT_HOVER}; }}"
                f"PushButton#sendBtn:pressed {{ background: {ACCENT_PRESSED}; }}"
                "PushButton#viewTabBtn, PushButton#quotaTab { background: transparent; "
                f"border: 1px solid transparent; color: {TEXT_DIM}; "
                "padding: 5px 14px; font-weight: bold; }"
                f"PushButton#viewTabBtn:hover, PushButton#quotaTab:hover "
                f"{{ background: {MUTED}; color: {TEXT}; }}"
                f"PushButton#viewTabBtn:checked, PushButton#quotaTab:checked "
                f"{{ background: {MUTED}; color: {TEXT}; border: 1px solid {ACCENT}; }}"
                "PushButton#quotaTitle { background: transparent; border: none; "
                f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(14)}px; "
                "font-weight: bold; padding: 4px 2px; text-align: left; }"
                f"PushButton#quotaTitle:hover {{ background: transparent; "
                f"color: {GREEN_TEXT}; border: none; }}"
                f"PushButton#quotaSmallBtn {{ padding: 5px 12px; font-size: {scaled_font_px(12)}px; }}")


class FPrimaryButton(PrimaryPushButton if FLUENT else QPushButton):
    """主操作按钮（新建任务/派活运行/保存类）。

    Fluent 暗色主题会把主题色提亮成高饱和薄荷绿，与降饱和设计冲突；
    因此 Fluent 路径用组件级样式锁定 ACCENT_STRONG，保留其交互动画。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                f"PrimaryPushButton {{ background: {ACCENT_STRONG}; color: {ON_ACCENT}; "
                f"border: 1px solid {ACCENT_STRONG}; border-radius: 10px; "
                "font-weight: bold; padding: 7px 16px; }"
                f"PrimaryPushButton:hover {{ background: {ACCENT_HOVER}; "
                f"border-color: {ACCENT}; }}"
                f"PrimaryPushButton:pressed {{ background: {ACCENT_PRESSED}; }}"
                f"PrimaryPushButton:focus {{ border: 1px solid {GREEN_TEXT}; }}"
                f"PrimaryPushButton:disabled {{ background: {SECONDARY}; "
                f"color: {TEXT_DIM}; border-color: {BORDER}; }}")


class FComboBox(ComboBox if FLUENT else QComboBox):
    """下拉框。Fluent 版 addItem 第二参是 icon，这里统一成 (text, userData)。
    Fluent 版自带浅色绘制，组件级锁定当前主题面 + 10px 圆角 + 深色弹窗。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                f"ComboBox {{ background: {SURFACE}; color: {TEXT}; "
                f"border: 1px solid {BORDER}; border-radius: 10px; "
                "padding: 5px 10px; min-height: 20px; }"
                f"ComboBox:hover {{ background: {MUTED}; "
                f"border-color: {BORDER_STRONG}; }}"
                f"ComboBox:focus {{ border: 1px solid {ACCENT}; }}"
                f"ComboBox QAbstractItemView {{ background: {SURFACE}; "
                f"color: {TEXT}; border: 1px solid {BORDER}; "
                "border-radius: 12px; outline: none; "
                f"selection-background-color: {MUTED}; "
                f"selection-color: {TEXT}; }}")

    def addItem(self, text, user_data=None):
        if FLUENT:
            super().addItem(text, userData=user_data)
        else:
            super().addItem(text, user_data)

    def currentData(self):
        try:
            return super().currentData()
        except Exception:  # noqa: BLE001
            return self.itemData(self.currentIndex())


class FLineEdit(LineEdit if FLUENT else QLineEdit):
    """单行输入。Fluent 版构造只收 parent，文本走 setText。"""

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        if text:
            self.setText(text)
        if FLUENT:
            # 锁定当前主题输入面与降饱和焦点边，避免 Fluent 主题提亮。
            self.setStyleSheet(
                f"LineEdit {{ background: {SURFACE}; color: {TEXT}; "
                f"border: 1px solid {BORDER}; border-radius: 10px; "
                "padding: 5px 8px; }"
                f"LineEdit:hover {{ border-color: {BORDER_STRONG}; }}"
                f"LineEdit:focus {{ border: 1px solid {ACCENT}; }}")
            if hasattr(self, "setCustomFocusedBorderColor"):
                self.setCustomFocusedBorderColor(ACCENT, ACCENT)


class FTextEdit(TextEdit if FLUENT else QTextEdit):
    """多行输入（派活单/验收单/备注）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                f"TextEdit {{ background: {SURFACE}; color: {TEXT}; "
                f"border: 1px solid {BORDER}; border-radius: 10px; "
                "padding: 5px 8px; }"
                f"TextEdit:hover {{ border-color: {BORDER_STRONG}; }}"
                f"TextEdit:focus {{ border: 1px solid {ACCENT}; }}")


class FSwitch(SwitchButton if FLUENT else QCheckBox):
    """开关：Fluent SwitchButton / 原生 QCheckBox，isChecked 语义一致。"""

    if FLUENT:
        # 让旧代码的 stateChanged 连接也能用（Fluent 信号名是 checkedChanged）
        stateChanged = SwitchButton.checkedChanged

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT and hasattr(self, "setCheckedIndicatorColor"):
            # 同主按钮：避免 Fluent 把开关提亮成薄荷绿。
            self.setCheckedIndicatorColor(ACCENT_STRONG, ACCENT_STRONG)


class FListWidget(ListWidget if FLUENT else QListWidget):
    """列表：Fluent 版带平滑滚动，API 与 QListWidget 一致。
    组件级锁定透明底 + 列表项 10px 圆角，避免 Fluent 浅色面。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                "ListWidget { background: transparent; border: none; "
                f"outline: none; color: {TEXT}; }}"
                "ListWidget::item { border: 1px solid transparent; "
                "border-radius: 10px; padding: 4px 8px; }"
                f"ListWidget::item:hover {{ background: {MUTED}; }}"
                f"ListWidget::item:selected {{ background: {MUTED}; "
                f"color: {TEXT}; border: 1px solid {BORDER}; }}")


class FScrollArea(ScrollArea if FLUENT else QScrollArea):
    """滚动区：Fluent 版带平滑滚动。透明底融入主区，不露浅色块。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if FLUENT:
            self.setStyleSheet(
                "ScrollArea { background: transparent; border: none; }"
                "ScrollArea > QWidget > QWidget { background: transparent; }")


class FProgressBar(ProgressBar if FLUENT else QProgressBar):
    """进度条：Fluent 版自带动画填充。"""


class FMenu(RoundMenu if FLUENT else QMenu):
    """右键菜单：Fluent RoundMenu / 原生 QMenu，统一 addAction(text)。"""

    def __init__(self, parent=None):
        if FLUENT:
            super().__init__("", parent)
        else:
            super().__init__(parent)

    def addAction(self, text):
        action = QAction(text, self)
        super().addAction(action)
        return action


def make_card(object_name=None):
    """卡片容器：一律 QFrame + QSS。

    Fluent CardWidget 自带浅色绘制、忽略应用 QSS 底色（截图浅灰大块
    的来源），故不用；圆角/边框/底色全走五档圆角体系的 QSS。"""
    card = QFrame()
    if object_name:
        card.setObjectName(object_name)
    return card


def fade_in(widget, duration=180, start=0.0):
    """淡入动画（150-250ms 克制档）：消息追加、页签切换用。"""
    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(start)
    widget.setGraphicsEffect(effect)
    anim = QPropertyAnimation(effect, b"opacity", widget)
    anim.setDuration(duration)
    anim.setStartValue(start)
    anim.setEndValue(1.0)
    anim.setEasingCurve(QEasingCurve.OutCubic)
    def _clear_effect():
        try:
            widget.setGraphicsEffect(None)
        except RuntimeError:  # widget 已删除
            pass
    anim.finished.connect(_clear_effect)
    anim.start(QPropertyAnimation.DeleteWhenStopped)
    return anim

def style_segmented(segmented):
    """把 Fluent 分段页签指示条锁定为降饱和 accent。"""
    if FLUENT and hasattr(segmented, "setIndicatorColor"):
        segmented.setIndicatorColor(ACCENT, ACCENT)
    if FLUENT:
        segmented.setStyleSheet(
            f"SegmentedWidget {{ background: {SURFACE}; "
            f"border: 1px solid {BORDER}; border-radius: 10px; }}"
            "SegmentedItem { border-radius: 10px; }")
    return segmented


import engine

# ---- 设计令牌（macOS 深色 / 浅色）----
# App Shell + 高密度 dashboard：扫描速度优先，1px 发丝边框，
# 状态一律「色点 + 文字」双通道；绿色主操作降饱和，避免刺眼亮按钮。
def _rgba(hex_color, alpha):
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i+2], 16) for i in (0, 2, 4))
    return f"rgba({r}, {g}, {b}, {alpha})"


def _glass_tokens(t):
    """玻璃层叠色由基础令牌派生，任一主题自动协调。"""
    return {
        "main_bg": (f"qlineargradient(x1:0, y1:0, x2:1, y2:1, "
                    f"stop:0 {t['SURFACE']}, stop:0.55 {t['BG_MAIN']}, "
                    f"stop:1 {t['INK']})"),
        "sidebar_bg": _rgba(t["INK"], 218),
        "card": _rgba(t["SURFACE"], 216),
        "inner_card": _rgba(t["PRIMARY_SURFACE"], 224),
        "hover": _rgba(t["MUTED"], 232),
        "composer_bg": _rgba(t["PRIMARY_SURFACE"], 238),
        "border": _rgba(t["BORDER_STRONG"], 105),
        "highlight": _rgba(t["TEXT_DIM"], 64),
        "dialog_bg": t["SURFACE"],
        "popup_bg": _rgba(t["SURFACE"], 250),
    }


# ---- macOS 主题（只保留深色 / 浅色两套）----
# 每版含全部语义令牌 + pill 三元组；靠表面明暗分层，克制低饱和。
THEMES = {
    "macos_dark": {  # macOS 深色：石墨碳黑分层，靠表面明暗而非硬边框
        "label": "macOS 深色", "dark": True,
        "INK": "#1C1C1E", "BG_MAIN": "#141416", "SURFACE": "#242426",
        "PRIMARY_SURFACE": "#2C2C2E", "SECONDARY": "#3A3A3C", "MUTED": "#2F2F31",
        "BORDER": "#38383A", "BORDER_STRONG": "#48484A",
        "TEXT": "#F5F5F7", "TEXT_DIM": "#AEAEB2",
        # ACCENT #0A84FF 只做暗色高亮字/聚焦描边；按钮填充用 #0071E3
        # （白字 4.70:1），hover/pressed 同样保证白字 >=4.5:1。
        "ACCENT": "#0A84FF", "ACCENT_STRONG": "#0071E3",
        "ACCENT_HOVER": "#006ED6", "ACCENT_PRESSED": "#005FBE",
        "INFO": "#0A84FF", "INFO_TEXT": "#64B5FF", "GREEN_TEXT": "#30D158",
        "RED": "#FF453A", "RED_TEXT": "#FF6961",
        "AMBER": "#FF9F0A", "AMBER_TEXT": "#FFB340",
        "PURPLE_TEXT": "#D8A6FF", "CYAN_TEXT": "#64D2FF",
        "DANGER_BG": "#C1271F", "DANGER_HOVER": "#A81F19",
        "DANGER_PRESSED": "#8F1A15", "DANGER_BORDER": "#E5483F",
        "WARN_SURFACE": "#2A2110", "WARN_BORDER": "#8A6D1F",
        "BLOCK_SURFACE": "#2E1717", "BLOCK_BORDER": "#8A3A36",
        "GRAY": "#98989D", "ON_ACCENT": "#FFFFFF",
        "PILL": {"green": ("#30D158", "#12301C", "#1F5C34"),
                 "amber": ("#FFB340", "#33240D", "#8A6D1F"),
                 "red": ("#FF6961", "#381A18", "#8A3A36"),
                 "blue": ("#64B5FF", "#122A42", "#24507E"),
                 "gray": ("#AEAEB2", "#2C2C2E", "#48484A")},
    },
    "macos_light": {  # macOS 浅色：纯净浅灰分层
        "label": "macOS 浅色", "dark": False,
        "INK": "#F2F2F7", "BG_MAIN": "#FFFFFF", "SURFACE": "#F9F9FB",
        "PRIMARY_SURFACE": "#F2F2F7", "SECONDARY": "#E5E5EA", "MUTED": "#E9E9EE",
        "BORDER": "#E3E3E8", "BORDER_STRONG": "#C7C7CC",
        "TEXT": "#1C1C1E", "TEXT_DIM": "#636366",
        # ACCENT #007AFF 只做聚焦描边/非文字高亮（白底 4.02:1 不作正文）；
        # 按钮填充 #0071E3（白字 4.70:1），文字高亮用 INFO_TEXT #0066CC。
        "ACCENT": "#007AFF", "ACCENT_STRONG": "#0071E3",
        "ACCENT_HOVER": "#006ED6", "ACCENT_PRESSED": "#005FBE",
        "INFO": "#007AFF", "INFO_TEXT": "#0066CC", "GREEN_TEXT": "#1E7A34",
        "RED": "#E03131", "RED_TEXT": "#C81E1E",
        "AMBER": "#E8890C", "AMBER_TEXT": "#8A5A00",
        "PURPLE_TEXT": "#7D3FC4", "CYAN_TEXT": "#0B6E8C",
        "DANGER_BG": "#C81E1E", "DANGER_HOVER": "#A81A1A",
        "DANGER_PRESSED": "#8F1616", "DANGER_BORDER": "#A81A1A",
        "WARN_SURFACE": "#FFF4D6", "WARN_BORDER": "#D9B36A",
        "BLOCK_SURFACE": "#FDECEA", "BLOCK_BORDER": "#E0A49E",
        "GRAY": "#6E6E73", "ON_ACCENT": "#FFFFFF",
        "PILL": {"green": ("#1E7A34", "#E4F4E8", "#A9D3B8"),
                 "amber": ("#8A5A00", "#FFF0D2", "#E0C288"),
                 "red": ("#C81E1E", "#FDE7E5", "#E8B3AE"),
                 "blue": ("#0066CC", "#E3EFFC", "#A9C8EC"),
                 "gray": ("#636366", "#F2F2F7", "#C7C7CC")},
    },
}
THEME_ORDER = ["macos_dark", "macos_light"]
DEFAULT_THEME = "macos_dark"
# 旧 config 主题迁移：原浅色版对应 macOS 浅色，其余旧深色版对应 macOS 深色。
LEGACY_THEME_MAP = {
    "midnight": "macos_dark",
    "graphite": "macos_dark",
    "slate": "macos_dark",
    "pine": "macos_dark",
    "porcelain": "macos_light",
}
CURRENT_THEME = DEFAULT_THEME


def normalize_theme_name(name):
    """现行主题原样返回；旧主题按明暗迁移；未知/空值回退默认深色。"""
    if name in THEMES:
        return name
    return LEGACY_THEME_MAP.get(name, DEFAULT_THEME)
GLASS_TOKENS = {}


def apply_theme(name):
    """把主题色板写进模块级令牌；旧名迁移、未知名字回退默认。返回实际主题名。"""
    global CURRENT_THEME, GLASS_TOKENS
    name = normalize_theme_name(name)
    t = THEMES[name]
    CURRENT_THEME = name
    for key, value in t.items():
        if key in ("label", "dark", "PILL"):
            continue
        globals()[key] = value
    globals()["BG_SIDEBAR"] = t["INK"]
    globals()["BG_CARD"] = t["SURFACE"]
    globals()["BG_HOVER"] = t["MUTED"]
    globals()["BG_COMPOSER"] = t["PRIMARY_SURFACE"]
    globals()["ACCENT_SOFT"] = t["MUTED"]
    # 分隔发丝线：深色 rgba(255,255,255,0.06) / 浅色 rgba(0,0,0,0.06)
    globals()["HAIRLINE"] = ("rgba(255, 255, 255, 15)" if t["dark"]
                             else "rgba(0, 0, 0, 15)")
    globals()["GREEN"] = t["ACCENT"]
    GLASS_TOKENS = _glass_tokens(t)
    globals()["STATUS_COLORS"] = {
        "completed": t["GREEN_TEXT"], "failed": t["RED_TEXT"],
        "running": t["AMBER_TEXT"], "idle": t["GRAY"],
        "paused": t["AMBER_TEXT"], "reviewing": t["CYAN_TEXT"],
        "interrupted": t["AMBER_TEXT"], "waiting_approval": t["AMBER_TEXT"],
        "rejected": t["RED_TEXT"], "blocked": t["RED_TEXT"]}
    globals()["ROLE_COLORS"] = {
        "系统": t["TEXT_DIM"], "规划": t["INFO_TEXT"], "监工": t["PURPLE_TEXT"],
        "执行": t["GREEN_TEXT"], "审查": t["CYAN_TEXT"], "老板": t["AMBER_TEXT"]}
    globals()["STATIONS"] = [
        ("planner", "规划", t["INFO_TEXT"]),
        ("supervisor", "监工", t["PURPLE_TEXT"]),
        ("executor", "执行", t["GREEN_TEXT"]),
        ("reviewer", "审查", t["CYAN_TEXT"])]
    globals()["PILL_STYLES"] = dict(t["PILL"])
    try:
        build_style.cache_clear()
    except Exception:
        pass
    return name


def resolve_theme_name(cfg):
    """env AGENT_LOOP_THEME 覆盖 config settings.theme（截图预览用）。"""
    env = (os.environ.get("AGENT_LOOP_THEME") or "").strip()
    if env in THEMES or env in LEGACY_THEME_MAP:
        return normalize_theme_name(env)
    name = ((cfg or {}).get("settings") or {}).get("theme")
    return normalize_theme_name(name)


apply_theme(DEFAULT_THEME)
# 苹果式圆角层级（连续圆角感 = 大半径 + 内边距配合，内外半径差≈间距）：
# 外层卡片/面板 16，横幅/菜单 14，内层区域 12，
# 按钮/输入/列表项 10，pill/进度条全圆。全局只用这五档。
RADIUS_OUTER = 16
RADIUS_BANNER = 14
RADIUS_INNER = 12
RADIUS_CONTROL = 10
RADIUS_PILL = 999
# P2 间距档位（4/8/12/16/20）：layout spacing/margins 只用这五档
SP_XS, SP_SM, SP_MD, SP_LG, SP_XL = 4, 8, 12, 16, 20
# 字阶（dashboard 密度 8）：标题 15-16 / 正文 13 / 次要 12 / 微标签 11。
# 标题、数字、状态标签走等宽字体；正文走无衬线，中文回退微软雅黑 UI。
# 字体栈仅已安装的生效（Qt 按字形逐级回退）；用户字体替换设置优先于此栈。
# Segoe UI Variable 为 Win11 自带，西文/数字比雅黑 UI 柔和，排在其前；
# 中文字形它没有，会自动落到 Microsoft YaHei UI。
DEFAULT_BODY_FAMILIES = ["SF Pro Text", "Inter", "PingFang SC",
                         "Segoe UI Variable", "Microsoft YaHei UI",
                         "Segoe UI", "sans-serif"]
DEFAULT_MONO_FAMILIES = ["SF Mono", "JetBrains Mono", "Cascadia Mono",
                         "Consolas", "Microsoft YaHei UI", "monospace"]
BODY_FAMILIES = list(DEFAULT_BODY_FAMILIES)
MONO_FAMILIES = list(DEFAULT_MONO_FAMILIES)
FONT = ", ".join(f'"{name}"' for name in BODY_FAMILIES)
FONT_MONO = ", ".join(f'"{name}"' for name in MONO_FAMILIES)
# 设置下拉里优先排前的常用字体（仅当系统已安装时出现；不打包字体文件）
COMMON_BODY_FONTS = ["SF Pro Text", "Inter", "PingFang SC",
                     "Segoe UI Variable", "Microsoft YaHei UI",
                     "Microsoft YaHei", "Source Han Sans SC", "思源黑体",
                     "Noto Sans SC", "IBM Plex Sans", "Segoe UI"]
COMMON_MONO_FONTS = ["SF Mono", "JetBrains Mono", "Cascadia Code",
                     "Cascadia Mono",
                     "Consolas", "Source Code Pro", "Fira Code",
                     "Microsoft YaHei UI"]

# 字体大小缩放：settings.fontScale，0.85–1.3，默认 1.0。
# 全局字体、mono_font/body_font、QSS 与内联样式的 font-size 统一乘此比例，
# 标题/正文/次级层级比例保持不变。
FONT_SCALE = 1.0
FONT_SCALE_OPTIONS = [(0.85, "85%"), (0.9, "90%"), (1.0, "100%（默认）"),
                      (1.1, "110%"), (1.2, "120%"), (1.3, "130%")]


def _valid_font_scale(value):
    """config fontScale 容错：非法回退 1.0，越界钳制到 0.85–1.3。"""
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return 1.0
    return min(1.3, max(0.85, scale))


def scaled_font_px(size):
    """基准字号 × FONT_SCALE，四舍五入，下限 9px 保可读。"""
    return max(9, round(size * FONT_SCALE))


def scale_qss_font_sizes(qss):
    """QSS 里写死的 font-size: NNpx 统一乘 FONT_SCALE。"""
    if FONT_SCALE == 1.0:
        return qss
    return re.sub(r"font-size:\s*(\d+(?:\.\d+)?)px",
                  lambda m: f"font-size: {scaled_font_px(float(m.group(1)))}px",
                  qss)


def installed_font_families():
    try:
        return list(QFontDatabase().families())
    except Exception:
        return []


def _valid_font(name, installed=None):
    """config 字体未安装则回退默认（返回空），不崩溃。"""
    name = (name or "").strip()
    if not name:
        return ""
    installed = installed_font_families() if installed is None else installed
    for fam in installed:
        if fam.lower() == name.lower():
            return fam
    return ""


def apply_fonts(body_family="", mono_family="", scale=None):
    """界面/等宽字体写入全局字体链；空或未安装 = 系统默认链。
    scale 非空时同步更新 FONT_SCALE（钳制 0.85–1.3）。"""
    global BODY_FAMILIES, MONO_FAMILIES, FONT, FONT_MONO, FONT_SCALE
    if scale is not None:
        FONT_SCALE = _valid_font_scale(scale)
    installed = installed_font_families()
    body = _valid_font(body_family, installed)
    mono = _valid_font(mono_family, installed)
    BODY_FAMILIES = ([body] if body else []) + [
        f for f in DEFAULT_BODY_FAMILIES if f != body]
    MONO_FAMILIES = ([mono] if mono else []) + [
        f for f in DEFAULT_MONO_FAMILIES if f != mono]
    FONT = ", ".join(f'"{name}"' for name in BODY_FAMILIES)
    FONT_MONO = ", ".join(f'"{name}"' for name in MONO_FAMILIES)
    body_font.cache_clear()
    mono_font.cache_clear()
    try:
        build_style.cache_clear()
    except Exception:
        pass
    app = QApplication.instance()
    if app is not None:
        app.setFont(body_font(13))
    return body, mono


@lru_cache(maxsize=16)
def body_font(pixel_size=13, bold=False):
    font = QFont()
    font.setFamilies(BODY_FAMILIES)
    font.setPixelSize(scaled_font_px(pixel_size))
    font.setBold(bold)
    return font


@lru_cache(maxsize=16)
def mono_font(pixel_size=12, bold=False, letter_spacing=0.0):
    font = QFont()
    font.setFamilies(MONO_FAMILIES)
    font.setPixelSize(scaled_font_px(pixel_size))
    font.setBold(bold)
    if letter_spacing:
        font.setLetterSpacing(QFont.AbsoluteSpacing, letter_spacing)
    return font


ROLE_SHORT = {"manual": "Muse / 人工", "agy": "Antigravity",
              "codebuddy": "WorkBuddy", "openai-compat": "API 员工"}

STATUS_LABELS = dict(getattr(engine, "STATUS_LABELS", {}) or {})
STATUS_LABELS.update({
    "running": "工作中", "reviewing": "审查中",
    "waiting_approval": "等你批准", "blocked": "需要处理",
    "completed": "已完成", "failed": "失败了", "paused": "已暂停",
    "interrupted": "已中断", "idle": "待开始", "rejected": "已拒绝"})

# P0 状态语言：字形全界面统一，颜色只表达状态
STATUS_GLYPHS = {"running": "◐", "reviewing": "◐", "waiting_approval": "?",
                 "blocked": "?", "completed": "✓", "failed": "●",
                 "paused": "●", "interrupted": "●", "idle": "●",
                 "rejected": "●"}
NEEDS_YOU_STATES = ("waiting_approval", "blocked")
TASK_GROUPS = [
    ("需要处理", NEEDS_YOU_STATES),
    ("正在工作", ("running", "reviewing")),
    ("最近完成", ("completed",)),
    ("暂停或失败", ("paused", "failed", "interrupted", "rejected")),
    ("历史任务", ("idle",)),
]


def _glyph_color(st):
    if st in NEEDS_YOU_STATES:
        return AMBER_TEXT
    if st == "completed":
        return GREEN_TEXT
    if st in ("failed", "rejected", "interrupted"):
        return RED_TEXT
    if st in ("running", "reviewing"):
        return INFO_TEXT
    return TEXT_DIM


def _task_meta_text(status, st):
    parts = []
    station = {"running": "监工/执行", "reviewing": "审查"}.get(st)
    if status.get("reviewRounds"):
        parts.append(f"审查 {status['reviewRounds']} 轮")
    attempts = status.get("attempts") or []
    if attempts:
        parts.append(f"第 {len(attempts)} 次尝试")
    if station:
        parts.insert(0, station)
    raw = status.get("startedAt") or status.get("createdAt")
    if raw and st in ("running", "reviewing"):
        try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            secs = max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))
            parts.append(f"{secs // 60:02d}:{secs % 60:02d}")
        except (ValueError, TypeError):
            pass
    return " · ".join(parts)

# ---- 四工位视图（Batch 2 UI，STATIONS 由 apply_theme 生成）----

# 状态 pill：语义色底 + 字（PILL_STYLES 由 apply_theme 按主题生成）


def _pill_kind(state_text):
    t = str(state_text or "")
    if any(k in t for k in ("PASS", "已汇报", "已规划", "已完成")):
        return "green"
    if any(k in t for k in ("运行中", "执行中", "审查中", "复核中", "待审批", "已中断", "已暂停", "已派发")):
        return "amber"
    if any(k in t for k in ("FAIL", "阻塞", "拒绝", "出错", "已失败", "NEEDS_REVISION")):
        return "red"
    if t in ("", "—", "待运行"):
        return "gray"
    return "blue"


def _pill_stylesheet(state_text):
    fg, bg, border = PILL_STYLES[_pill_kind(state_text)]
    return (f"color: {fg}; background: {bg}; border: 1px solid {border};"
            " border-radius: 999px; padding: 2px 10px;")


def _station_for_event(ev):
    """事件归属工位：先按 type 前缀，再按 role 字段，system 归规划。"""
    t = str((ev or {}).get("type") or "")
    if t.startswith("executor_"):
        return "executor"
    if t.startswith("review_"):
        return "reviewer"
    if t.startswith(("approval_", "message_")):
        return "planner"
    if t.startswith(("attempt_", "run_")):
        return "supervisor"
    role = str((ev or {}).get("role") or "")
    return role if role in ("planner", "supervisor", "executor", "reviewer") else "planner"


def _event_summary(ev):
    data = (ev or {}).get("data") or {}
    if not isinstance(data, dict):
        data = {}
    bits = []
    for key in ("verdict", "status", "summary", "briefSummary", "messageId",
                "attemptId", "findingsCount", "blockCause", "reason"):
        val = data.get(key)
        if val not in (None, ""):
            bits.append(f"{key}={val}")
    text = " · ".join(str(b) for b in bits)
    return text[:160]


def _heartbeat_text(status):
    raw = (status or {}).get("heartbeatAt")
    if not raw:
        return "最后心跳 —"
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))
    except (ValueError, TypeError):
        return "最后心跳 —"
    if secs < 60:
        return f"最后心跳 {secs} 秒前"
    return f"最后心跳 {secs // 60} 分 {secs % 60} 秒前"

@lru_cache(maxsize=2)
def build_style(glass=True):
    """当前 macOS 主题样式表。

    glass=True 时保留半透明层叠与 DWM 背景，但配色仍服从当前主题令牌；
    窗口保持不透明，确保文字对比度稳定。
    """
    if glass:
        main_bg = GLASS_TOKENS["main_bg"]
        sidebar_bg = GLASS_TOKENS["sidebar_bg"]
        card = GLASS_TOKENS["card"]
        inner_card = GLASS_TOKENS["inner_card"]
        hover = GLASS_TOKENS["hover"]
        composer_bg = GLASS_TOKENS["composer_bg"]
        border = GLASS_TOKENS["border"]
        highlight = GLASS_TOKENS["highlight"]
        dialog_bg = GLASS_TOKENS["dialog_bg"]
        popup_bg = GLASS_TOKENS["popup_bg"]
    else:
        main_bg = BG_MAIN
        sidebar_bg = BG_SIDEBAR
        card = BG_CARD
        inner_card = PRIMARY_SURFACE
        hover = BG_HOVER
        composer_bg = BG_COMPOSER
        border = BORDER
        highlight = BORDER_STRONG
        dialog_bg = BG_MAIN
        popup_bg = BG_CARD
    qss = f"""
QMainWindow, .QWidget {{ background: {main_bg}; color: {TEXT};
    font-family: {FONT}; font-size: 13px; }}
QFrame#sidebar {{ background: {sidebar_bg}; border: none;
    border-right: 1px solid {HAIRLINE}; }}
QWidget#mainArea {{ background: {main_bg}; }}
/* 左右分隔手柄：命中区 6px，视觉 1px 发丝线，悬停变 accent。 */
QSplitter#mainSplitter {{ background: transparent; border: none; }}
QSplitter#mainSplitter::handle {{ background: transparent; border: none; }}
QFrame#sidebar QLabel, QFrame#sidebar .QListWidget {{ background: transparent; }}
QLabel#appTitle {{ color: {TEXT}; font-family: {FONT_MONO}; font-size: 16px;
    font-weight: bold; background: transparent; }}
QLabel#sectionLabel {{ color: {TEXT_DIM}; font-family: {FONT_MONO};
    font-size: 11px; font-weight: bold; background: transparent; }}
QLabel#sidebarSection {{ color: {TEXT_DIM}; font-size: 11px; font-weight: bold;
    padding: 8px 0px 0px 8px; background: transparent; }}
QLabel#pageTitle {{ color: {TEXT}; font-family: {FONT_MONO}; font-size: 15px;
    font-weight: bold; background: transparent; }}
QLabel#roleName {{ color: {TEXT_DIM}; font-family: {FONT_MONO}; font-size: 11px;
    font-weight: bold; background: transparent; }}
QLabel#roleChip {{ color: {TEXT}; background: {hover}; border: 1px solid {border};
    border-radius: 999px; padding: 2px 8px; font-family: {FONT_MONO};
    font-size: 11px; font-weight: bold; }}
QLabel#dim {{ color: {TEXT_DIM}; font-size: 12px; background: transparent; }}
/* 普通 QLabel 必须显式给浅色：.QWidget 精确类选择器不匹配子类，
   颜色不会继承，漏掉就会黑字压深底。Fluent 内部标签自带控件级样式表，
   优先级高于应用级，不会被这里污染。 */
QLabel {{ color: {TEXT}; background: transparent; }}
/* 次要按钮减法：默认透明无边框（保留 1px 透明边防跳动），hover 浮现柔和底 */
.QPushButton {{ background: transparent; color: {TEXT};
    border: 1px solid transparent; border-radius: 10px; padding: 6px 12px;
    outline: none; }}
.QPushButton:hover {{ background: {hover}; border-color: {HAIRLINE}; }}
.QPushButton:pressed {{ background: {SECONDARY}; }}
.QPushButton:focus {{ border: 1px solid {ACCENT}; outline: none; }}
.QPushButton:disabled {{ color: {GRAY}; background: transparent; }}
QPushButton#newTask, QPushButton#runBtn {{ background: {ACCENT_STRONG};
    color: {ON_ACCENT}; font-weight: bold; border: 1px solid {ACCENT_STRONG};
    border-radius: 10px; padding: 8px 16px; }}
QPushButton#newTask {{ text-align: left; padding: 9px 12px; }}
QPushButton#newTask:hover, QPushButton#runBtn:hover {{
    background: {ACCENT_HOVER}; border-color: {ACCENT}; }}
QPushButton#newTask:pressed, QPushButton#runBtn:pressed {{
    background: {ACCENT_PRESSED}; }}
QPushButton#newTask:focus, QPushButton#runBtn:focus {{
    border: 1px solid {GREEN_TEXT}; }}
QPushButton#runBtn:disabled {{ background: {SECONDARY}; color: {TEXT_DIM};
    border-color: {border}; }}
.QPushButton#settingsBtn {{ text-align: left; padding: 8px 12px; border-radius: 10px; }}
.QListWidget {{ border: none; outline: none; background: transparent; color: {TEXT}; }}
.QListWidget::item {{ border: none; border-radius: 10px; padding: 4px 8px; }}
.QListWidget::item:hover {{ background: {hover}; }}
.QListWidget::item:selected {{ background: {SECONDARY}; color: {TEXT};
    border: none; border-radius: 10px; }}
.QListWidget:focus {{ border: 1px solid {ACCENT}; border-radius: 10px; outline: none; }}
.QListWidget#settingsNav {{ background: {sidebar_bg}; border-radius: 16px;
    border: 1px solid {border}; padding: 4px; }}
.QListWidget#settingsNav::item {{ padding: 8px 12px; }}
.QComboBox {{ background: {card}; color: {TEXT}; border: 1px solid {border};
    border-radius: 10px; padding: 5px 10px; min-height: 20px; }}
.QComboBox:hover {{ background: {hover}; border-color: {BORDER_STRONG}; }}
.QComboBox:focus {{ border: 1px solid {ACCENT}; outline: none; }}
.QComboBox::drop-down {{ border: none; width: 18px; }}
.QComboBox QAbstractItemView {{ background: {popup_bg}; color: {TEXT};
    border: 1px solid {border}; border-radius: 12px; outline: none;
    selection-background-color: {MUTED}; selection-color: {TEXT}; }}
.QLineEdit, .QTextEdit {{ background: transparent; color: {TEXT}; border: none; }}
/* 填写框兜底可见性：Fluent 版自带深色面，应用级规则补齐边框/焦点；
   回退版靠这里拿到深色面 + 1px 边框。设置页的框必须一眼能看见。 */
FLineEdit, FTextEdit {{ background: {card}; color: {TEXT};
    border: 1px solid {border}; border-radius: 10px; padding: 5px 8px;
    min-height: 31px; selection-background-color: {SECONDARY}; }}
FLineEdit:hover, FTextEdit:hover {{ border-color: {BORDER_STRONG}; }}
FLineEdit:focus, FTextEdit:focus {{ border: 1px solid {ACCENT}; background: {hover}; outline: none; }}
QSpinBox {{ background: {card}; color: {TEXT}; border: 1px solid {border};
    border-radius: 10px; padding: 6px 8px; min-height: 24px;
    selection-background-color: {SECONDARY}; }}
QSpinBox:hover {{ border-color: {BORDER_STRONG}; }}
QSpinBox:focus {{ border: 1px solid {ACCENT}; outline: none; }}
QSpinBox::up-button, QSpinBox::down-button {{ background: {hover};
    border-left: 1px solid {border}; width: 18px; }}
QSpinBox::up-button {{ border-top-right-radius: 10px; }}
QSpinBox::down-button {{ border-bottom-right-radius: 10px; }}
QFrame#composer, CardWidget#composer {{ background: {composer_bg};
    border: 1px solid {border}; border-radius: 16px; }}
QFrame#card, CardWidget#card {{ background: {card}; border: 1px solid {border};
    border-radius: 16px; }}
.QTabWidget::pane {{ border: none; background: transparent; }}
.QTabBar::tab {{ background: transparent; color: {TEXT_DIM}; padding: 4px 12px;
    border: none; border-radius: 10px; }}
.QTabBar::tab:hover {{ color: {TEXT}; background: {hover}; }}
.QTabBar::tab:selected {{ background: {MUTED}; color: {TEXT};
    border: 1px solid {ACCENT}; }}
QFrame#msg {{ background: transparent; border: none; }}
.QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QWidget#qt_scrollarea_viewport {{ background: transparent; }}
/* 类型选择器匹配 Fluent ScrollArea 子类；只作用于滚动区本身，
   不像控件级无选择器样式表那样级联抹掉子控件背景/边框。 */
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QWidget#qt_scrollarea_viewport {{ background: transparent; }}
/* Fluent 控件类型选择器兜底（组件级样式为主，这里防漏网浅色面） */
PushButton {{ background: transparent; color: {TEXT};
    border: 1px solid transparent; border-radius: 10px; padding: 6px 12px;
    outline: none; }}
ComboBox {{ background: {card}; color: {TEXT}; border: 1px solid {border};
    border-radius: 10px; padding: 5px 10px; }}
ListWidget {{ background: transparent; border: none; color: {TEXT}; }}
SegmentedWidget {{ background: {card}; border: 1px solid {border};
    border-radius: 10px; }}
SegmentedItem {{ border-radius: 10px; }}
QScrollBar:vertical {{ background: transparent; width: 5px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {BORDER_STRONG}; border-radius: 999px;
    min-height: 28px; }}
QScrollBar::handle:vertical:hover {{ background: {GRAY}; }}
QScrollBar:horizontal {{ background: transparent; height: 5px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {BORDER_STRONG}; border-radius: 999px;
    min-width: 28px; }}
QScrollBar::handle:horizontal:hover {{ background: {GRAY}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0;
    background: transparent; border: none; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QDialog {{ background: {dialog_bg}; color: {TEXT}; }}
QDialog .QLineEdit, QDialog QSpinBox {{ background: {card}; color: {TEXT};
    border: 1px solid {border}; border-radius: 10px; padding: 5px 8px; }}
QDialog .QLineEdit:hover, QDialog QSpinBox:hover,
QDialog .QTextEdit:hover {{ border-color: {BORDER_STRONG}; }}
QDialog .QLineEdit:focus, QDialog QSpinBox:focus, QDialog .QTextEdit:focus {{
    border: 1px solid {ACCENT}; }}
.QCheckBox:focus {{ color: {TEXT}; }}
QDialog .QTextEdit {{ background: {card}; color: {TEXT};
    border: 1px solid {border}; border-radius: 10px; }}
.QCheckBox {{ spacing: 6px; background: transparent; color: {TEXT}; }}
.QMenu {{ background: {popup_bg}; color: {TEXT}; border: 1px solid {border};
    border-radius: 14px; padding: 6px; }}
.QMenu::item {{ padding: 6px 22px; border-radius: 10px; }}
.QMenu::item:selected {{ background: {MUTED}; color: {TEXT}; }}
.QMenu::separator {{ height: 1px; background: {HAIRLINE}; margin: 4px 8px; }}
QFrame#quotaPanel {{ background: {card}; border: 1px solid {border};
    border-radius: 16px; }}
QFrame#quotaCard, CardWidget#quotaCard {{ background: {inner_card};
    border: 1px solid {border}; border-radius: 12px; }}
.QPushButton#quotaTitle {{ background: transparent; border: none; color: {TEXT};
    font-family: {FONT_MONO}; font-size: 14px; font-weight: bold;
    padding: 4px 2px; text-align: left; }}
.QPushButton#quotaTitle:hover {{ background: transparent; color: {GREEN_TEXT};
    border: none; }}
.QPushButton#quotaTitle:focus {{ border: 1px solid {ACCENT}; }}
.QPushButton#quotaTab {{ background: transparent; border: 1px solid transparent;
    color: {TEXT_DIM}; border-radius: 10px; padding: 5px 12px; }}
.QPushButton#quotaTab:hover {{ background: {hover}; color: {TEXT}; }}
.QPushButton#quotaTab:checked {{ background: {MUTED}; color: {TEXT};
    border: 1px solid {ACCENT}; }}
.QPushButton#quotaSmallBtn {{ border-radius: 10px; padding: 5px 12px; font-size: 12px; }}
QToolTip {{ background: {popup_bg}; color: {TEXT}; border: 1px solid {border};
    border-radius: 10px; padding: 6px 10px; }}
QFrame#statusStrip {{ background: {card}; border: 1px solid {border};
    border-radius: 12px; }}
QFrame#stationCard, CardWidget#stationCard {{ background: {card};
    border: 1px solid {border}; border-radius: 16px; }}
QFrame#stationSummary {{ background: {inner_card}; border: 1px solid {border};
    border-radius: 12px; }}
QFrame#inboxCard, CardWidget#inboxCard {{ background: {card};
    border: 1px solid {border}; border-radius: 16px; }}
QFrame#inboxItem {{ background: {inner_card}; border: 1px solid {border};
    border-radius: 12px; }}
QFrame#approvalBanner {{ background: {WARN_SURFACE}; border: 1px solid {WARN_BORDER};
    border-radius: 14px; }}
QFrame#blockedBanner {{ background: {BLOCK_SURFACE}; border: 1px solid {BLOCK_BORDER};
    border-radius: 14px; }}
QPushButton#dangerBtn, PushButton#dangerBtn {{ background: {DANGER_BG}; color: {ON_ACCENT}; font-weight: bold;
    border: 1px solid {DANGER_BORDER}; border-radius: 10px; padding: 6px 14px; }}
QPushButton#dangerBtn:hover, PushButton#dangerBtn:hover {{ background: {DANGER_HOVER}; border-color: {RED}; }}
QPushButton#dangerBtn:pressed, PushButton#dangerBtn:pressed {{ background: {DANGER_PRESSED}; }}
QPushButton#dangerBtn:focus, PushButton#dangerBtn:focus {{ border: 1px solid {RED_TEXT}; }}
QPushButton#dangerBtn:disabled, PushButton#dangerBtn:disabled {{ background: {SECONDARY}; color: {TEXT_DIM};
    border-color: {border}; }}
QPushButton#secondaryActionBtn, PushButton#secondaryActionBtn {{ background: {inner_card}; color: {TEXT};
    border: 1px solid {border}; border-radius: 10px; padding: 6px 14px;
    font-weight: bold; }}
QPushButton#secondaryActionBtn:hover, PushButton#secondaryActionBtn:hover {{ background: {hover}; border-color: {ACCENT}; }}
QPushButton#secondaryActionBtn:pressed, PushButton#secondaryActionBtn:pressed {{ background: {SECONDARY}; }}
QPushButton#secondaryActionBtn:focus, PushButton#secondaryActionBtn:focus {{ border: 1px solid {ACCENT}; }}
QPushButton#secondaryActionBtn:disabled, PushButton#secondaryActionBtn:disabled {{ background: {card}; color: {TEXT_DIM};
    border-color: {border}; }}
QPushButton#sendBtn, PushButton#sendBtn {{ background: {ACCENT_STRONG}; color: {ON_ACCENT};
    border: 1px solid {ACCENT}; border-radius: 10px; padding: 6px 16px; font-weight: bold; }}
QPushButton#sendBtn:hover, PushButton#sendBtn:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#sendBtn:pressed, PushButton#sendBtn:pressed {{ background: {ACCENT_PRESSED}; }}
QPushButton#sendBtn:focus, PushButton#sendBtn:focus {{ border: 1px solid {GREEN_TEXT}; }}
QPushButton#sendBtn:disabled, PushButton#sendBtn:disabled {{ background: {SECONDARY}; color: {TEXT_DIM};
    border-color: {border}; }}
QPushButton#viewTabBtn, PushButton#viewTabBtn {{ background: transparent; border: 1px solid transparent;
    color: {TEXT_DIM}; border-radius: 10px; padding: 5px 14px; font-weight: bold; }}
QPushButton#viewTabBtn:hover, PushButton#viewTabBtn:hover {{ background: {hover}; color: {TEXT}; }}
QPushButton#viewTabBtn:pressed, PushButton#viewTabBtn:pressed {{ background: {SECONDARY}; }}
QPushButton#viewTabBtn:focus, PushButton#viewTabBtn:focus {{ border: 1px solid {ACCENT}; }}
QPushButton#viewTabBtn:checked, PushButton#viewTabBtn:checked {{ background: {MUTED}; color: {TEXT};
    border: 1px solid {ACCENT}; }}
"""
    return scale_qss_font_sizes(qss)


STYLE = build_style(True)



class Worker(QObject):
    """在 QThread 里跑耗时函数（任务运行/健康检查），日志逐行回传 UI。"""
    log = pyqtSignal(str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        try:
            result = self._fn(self.log.emit)
            self.done.emit(result)
        except Exception as err:  # noqa: BLE001
            self.failed.emit(str(err))


_BG_THREADS = set()


def dot_label(color):
    lab = QLabel("●")
    lab.setStyleSheet(f"color: {color}; font-size: {scaled_font_px(10)}px; background: transparent;")
    lab.setAlignment(Qt.AlignCenter)
    lab.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    lab.setMinimumWidth(scaled_font_px(14))
    return lab


class EmployeesPanel(QWidget):
    """员工库面板：健康状态、到期日、命令/模型/思考档编辑、启用开关。

    嵌入设置「工位与员工」页使用；EmployeesDialog 是它的弹窗包装（兼容旧入口）。
    """

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.cfg = window.cfg
        self._current_id = None

        layout = QHBoxLayout(self)
        self.list = FListWidget()
        self.list.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.list.setMinimumWidth(scaled_font_px(220))
        for emp in self.cfg["employees"]:
            self.list.addItem(QListWidgetItem(f"{emp['name']}\n{emp['id']} · {emp['type']}"))
        self.list.currentRowChanged.connect(self._load)
        layout.addWidget(self.list)

        form = QVBoxLayout()
        self.health_label = QLabel("健康状态：未检查")
        self.health_label.setObjectName("dim")
        form.addWidget(self.health_label)

        def field(label):
            lab = QLabel(label)
            lab.setObjectName("sectionLabel")
            form.addWidget(lab)
            edit = FLineEdit()
            form.addWidget(edit)
            return edit

        self.f_name = field("名称")
        self.f_enabled = FSwitch("启用")
        form.addWidget(self.f_enabled)
        self.f_expiry = field("会员到期日（自己填，如 2027-01-31）")
        self.f_command = field("命令模板（{prompt}/{model}/{effort} 占位符）")
        row = QHBoxLayout()
        self.f_model = FLineEdit(); self.f_model.setPlaceholderText("模型")
        self.f_effort = FLineEdit(); self.f_effort.setPlaceholderText("思考档")
        row.addWidget(self.f_model); row.addWidget(self.f_effort)
        form.addLayout(row)
        self.f_health = field("健康检查命令")
        self.f_base_url = field("API baseUrl（仅 API 型）")
        self.f_key_env = field("API Key 环境变量名（仅 API 型，Key 本身绝不填这里）")
        form.addWidget(QLabel("备注"))
        self.f_notes = FTextEdit()
        self.f_notes.setFixedHeight(70)
        form.addWidget(self.f_notes)

        btn_row = QHBoxLayout()
        save_btn = FPrimaryButton("保存")
        save_btn.clicked.connect(self._save)
        health_btn = FButton("健康检查全部")
        health_btn.clicked.connect(lambda: self.window.refresh_health())
        btn_row.addWidget(save_btn); btn_row.addWidget(health_btn)
        btn_row.addStretch(1)
        form.addLayout(btn_row)
        layout.addLayout(form, 1)
        if self.cfg["employees"]:
            self.list.setCurrentRow(0)

    def _load(self, row):
        if row < 0 or row >= len(self.cfg["employees"]):
            return
        emp = self.cfg["employees"][row]
        self._current_id = emp["id"]
        self.f_name.setText(emp.get("name", ""))
        self.f_enabled.setChecked(emp.get("enabled") is not False)
        self.f_expiry.setText(emp.get("expiryDate", ""))
        self.f_command.setText(emp.get("command", ""))
        self.f_model.setText(emp.get("model", ""))
        self.f_effort.setText(emp.get("effort", ""))
        self.f_health.setText(emp.get("healthCheck", ""))
        self.f_base_url.setText(emp.get("baseUrl", ""))
        self.f_key_env.setText(emp.get("apiKeyEnv", ""))
        self.f_notes.setPlainText(emp.get("notes", ""))
        health = self.window.health_cache.get(emp["id"])
        if health:
            ok, detail = health
            mark = "正常" if ok else ("异常" if ok is False else "未知")
            self.health_label.setText(f"健康状态：{mark}（{detail}）")
        else:
            self.health_label.setText("健康状态：未检查")

    def _save(self):
        emp = engine.get_employee(self.cfg, self._current_id)
        if emp is None:
            return
        emp["name"] = self.f_name.text().strip() or emp["name"]
        emp["enabled"] = self.f_enabled.isChecked()
        emp["expiryDate"] = self.f_expiry.text().strip()
        emp["command"] = self.f_command.text().strip()
        emp["model"] = self.f_model.text().strip()
        emp["effort"] = self.f_effort.text().strip()
        emp["healthCheck"] = self.f_health.text().strip()
        if emp.get("type") == "api":
            emp["baseUrl"] = self.f_base_url.text().strip()
            emp["apiKeyEnv"] = self.f_key_env.text().strip()
        emp["notes"] = self.f_notes.toPlainText().strip()
        engine.save_config(self.cfg)
        row = self.list.currentRow()
        if 0 <= row < self.list.count():
            self.list.item(row).setText(f"{emp['name']}\n{emp['id']} · {emp['type']}")
        self.window.refresh_role_combos()
        self.window.refresh_health_dots()
        QMessageBox.information(self, "已保存", f"员工 {emp['id']} 的设置已保存到 config.json")


class EmployeesDialog(QDialog):
    """员工库弹窗（兼容包装，设置里用的是 EmployeesPanel）。"""

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("工位与员工")
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        layout.addWidget(EmployeesPanel(window, self))
        close_btn = FButton("关闭")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn)


# ---------- 设置 ----------

def _page_scroll(widget):
    area = FScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(widget)
    # 注意：不能在这里 setStyleSheet("background: transparent; ...")，
    # 无选择器的声明会级联到全部子控件，把设置页输入框的背景/边框
    # 一起抹掉（框消失的真凶）。透明样式走全局 QSS 的 QScrollArea 规则。
    return area


def _section_title(text):
    lab = QLabel(text)
    lab.setObjectName("pageTitle")
    return lab


def _dim_label(text):
    lab = QLabel(text)
    lab.setObjectName("dim")
    lab.setWordWrap(True)
    return lab


class _DictEditDialog(QDialog):
    """通用条目编辑弹窗：fields=[(key,label,kind,options)]，kind: text/area/check/combo。"""

    def __init__(self, parent, title, fields, values):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 420)
        self._fields = fields
        self._edits = {}
        lay = QVBoxLayout(self)
        for key, label, kind, options in fields:
            if kind != "check":
                lay.addWidget(QLabel(label))
            value = values.get(key, "")
            if kind == "check":
                edit = FSwitch(label)
                edit.setChecked(value is not False)
                lay.addWidget(edit)
            elif kind == "area":
                edit = FTextEdit()
                edit.setPlainText(str(value or ""))
                edit.setFixedHeight(84)
                lay.addWidget(edit)
            elif kind == "combo":
                edit = FComboBox()
                for opt_value, opt_label in options:
                    edit.addItem(opt_label, opt_value)
                    if opt_value == value:
                        edit.setCurrentIndex(edit.count() - 1)
                lay.addWidget(edit)
            else:
                edit = FLineEdit(str(value or ""))
                lay.addWidget(edit)
            self._edits[key] = (kind, edit)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel = FButton("取消")
        cancel.clicked.connect(self.reject)
        ok = FPrimaryButton("保存")
        ok.setObjectName("runBtn")
        ok.clicked.connect(self.accept)
        btn_row.addWidget(cancel)
        btn_row.addWidget(ok)
        lay.addLayout(btn_row)

    def values(self):
        out = {}
        for key, (kind, edit) in self._edits.items():
            if kind == "check":
                out[key] = edit.isChecked()
            elif kind == "area":
                out[key] = edit.toPlainText().strip()
            elif kind == "combo":
                out[key] = edit.currentData()
            else:
                out[key] = edit.text().strip()
        return out


class SettingsDialog(QDialog):
    """设置：左导航 + 右内容页（仿 Codex/Claude 设置）。

    页面：通用 / 工位与员工 / 已归档会话 / MCP 服务器 / 连接器 /
    浏览器 / 数据管理 / 安全与权限 / 关于。所有修改持久化到 config.json。
    """

    PAGES = ["通用", "工位与员工", "已归档会话", "MCP 服务器", "连接器",
             "浏览器", "数据管理", "安全与权限", "关于"]

    def __init__(self, window, start_page=None):
        super().__init__(window)
        self.window = window
        self.cfg = window.cfg
        self._thread = None
        self._worker = None
        self._archived_loaded = False
        self._data_stats_loaded = False
        self._data_stats_loading = False
        self.setWindowTitle("设置")
        self.resize(900, 620)

        root = QHBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)
        self.nav = FListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.nav.setMinimumWidth(scaled_font_px(168))
        for name in self.PAGES:
            self.nav.addItem(QListWidgetItem(name))
        root.addWidget(self.nav)

        self.stack = QStackedWidget()
        self.stack.addWidget(_page_scroll(self._page_general()))
        self.stack.addWidget(_page_scroll(self._page_roles()))
        self.stack.addWidget(self._page_archived())
        self.stack.addWidget(self._page_mcp())
        self.stack.addWidget(self._page_connectors())
        self.stack.addWidget(_page_scroll(self._page_browser()))
        self.stack.addWidget(_page_scroll(self._page_data()))
        self.stack.addWidget(_page_scroll(self._page_safety()))
        self.stack.addWidget(_page_scroll(self._page_about()))
        for i in range(self.stack.count()):
            page = self.stack.widget(i)
            inner = page.widget() if isinstance(page, QScrollArea) else page
            if inner is not None and inner.layout() is not None:
                inner.layout().setContentsMargins(8, 4, 8, 4)
                inner.layout().setSpacing(8)
        root.addWidget(self.stack, 1)
        self.nav.currentRowChanged.connect(self._on_nav_changed)
        start = self.PAGES.index(start_page) if start_page in self.PAGES else 0
        self.nav.setCurrentRow(start)

    def _on_nav_changed(self, index):
        self.stack.setCurrentIndex(index)
        page_name = self.PAGES[index] if 0 <= index < len(self.PAGES) else ""
        if page_name == "已归档会话" and not self._archived_loaded:
            self._archived_loaded = True
            self._refresh_archived()
        elif page_name == "数据管理" and not self._data_stats_loaded:
            self._data_stats_loaded = True
            self._refresh_data_stats()
        fade_in(self.stack.currentWidget(), duration=160, start=0.4)

    def _run_bg(self, fn, on_done, on_fail):
        thread = QThread()
        worker = Worker(fn)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)

        def _safe_done(res):
            if self.isVisible():
                on_done(res)

        def _safe_fail(err):
            if self.isVisible():
                on_fail(err)

        worker.done.connect(_safe_done)
        worker.failed.connect(_safe_fail)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        pair = (thread, worker)
        _BG_THREADS.add(pair)

        def _cleanup():
            _BG_THREADS.discard(pair)
            worker.deleteLater()
            thread.deleteLater()

        thread.finished.connect(_cleanup)
        thread.start()

    # ---- 通用 ----
    def _page_general(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(12)
        lay.addWidget(_section_title("通用"))
        lay.addWidget(_dim_label("运行节奏与外观。改完点保存，下一轮任务生效。"))
        settings = self.cfg["settings"]

        lay.addWidget(QLabel("界面主题（macOS 深色 / 浅色）"))
        self.g_theme = FComboBox()
        for key in THEME_ORDER:
            self.g_theme.addItem(THEMES[key]["label"], key)
            if key == normalize_theme_name(settings.get("theme")):
                self.g_theme.setCurrentIndex(self.g_theme.count() - 1)
        lay.addWidget(self.g_theme)
        lay.addWidget(_dim_label("保存后全局样式即时切换；已有控件的组件级样式"
                                 "重启后完全一致。"))

        def font_combo(common, current):
            combo = FComboBox()
            installed = installed_font_families()
            combo.addItem("系统默认", "")
            ordered = [f for f in common
                       if any(f.lower() == i.lower() for i in installed)]
            ordered += [f for f in installed if f not in ordered]
            for fam in ordered:
                combo.addItem(fam, fam)
                if fam == (current or ""):
                    combo.setCurrentIndex(combo.count() - 1)
            return combo

        lay.addWidget(QLabel("界面字体（仅系统已安装字体）"))
        self.g_font = font_combo(COMMON_BODY_FONTS, settings.get("fontFamily"))
        lay.addWidget(self.g_font)
        lay.addWidget(QLabel("等宽字体（标题/数字/状态/事件流）"))
        self.g_mono_font = font_combo(COMMON_MONO_FONTS,
                                      settings.get("monoFontFamily"))
        lay.addWidget(self.g_mono_font)

        lay.addWidget(QLabel("字体大小"))
        self.g_font_scale = FComboBox()
        _cur_scale = _valid_font_scale(settings.get("fontScale", 1.0))
        for _value, _label in FONT_SCALE_OPTIONS:
            self.g_font_scale.addItem(_label, _value)
            if abs(_value - _cur_scale) < 1e-9:
                self.g_font_scale.setCurrentIndex(
                    self.g_font_scale.count() - 1)
        lay.addWidget(self.g_font_scale)
        lay.addWidget(_dim_label("保存后全局字号即时按比例缩放（85%–130%）；"
                                 "个别已有控件重启后完全一致。"))

        self.g_glass = FSwitch("液态玻璃效果（半透明层叠 + 高光描边）")
        self.g_glass.setChecked(settings.get("glassEffect") is True)
        self.g_glass.stateChanged.connect(self._on_glass_toggled)
        lay.addWidget(self.g_glass)
        lay.addWidget(_dim_label("切换即时生效。窗口保持不透明深色以保证文字可读，"
                                 "Windows 上同时尝试亚克力/云母背景。"))

        def spin(label, value, lo, hi, suffix):
            lay.addWidget(QLabel(label))
            box = QSpinBox()
            box.setRange(lo, hi)
            box.setValue(value)
            box.setSuffix(suffix)
            lay.addWidget(box)
            return box

        self.g_rounds = spin("最大返工轮数（监工派活给执行的最大次数）",
                             int(settings.get("maxRounds") or 2), 1, 10, " 轮")
        self.g_task_timeout = spin("单次任务超时",
                                   max(1, int((settings.get("taskTimeoutMs") or 1800000) / 60000)),
                                   1, 240, " 分钟")
        self.g_health_timeout = spin("健康检查超时",
                                     max(1, int((settings.get("healthTimeoutMs") or 15000) / 1000)),
                                     1, 120, " 秒")

        lay.addWidget(QLabel("监工默认思考档（写入当前监工员工）"))
        self.g_sup_effort = self._effort_combo("supervisor")
        lay.addWidget(self.g_sup_effort)
        lay.addWidget(QLabel("执行默认思考档（写入当前执行员工）"))
        self.g_exec_effort = self._effort_combo("executor")
        lay.addWidget(self.g_exec_effort)

        save = FPrimaryButton("保存通用设置")
        save.setObjectName("runBtn")
        save.clicked.connect(self._save_general)
        lay.addWidget(save)
        lay.addStretch(1)
        return page

    def _effort_combo(self, role):
        combo = FComboBox()
        emp = engine.get_employee(
            self.cfg, (self.cfg["roles"].get(role) or {}).get("employeeId")) or {}
        for value, label in [("", "不指定"), ("low", "low（省额度）"),
                             ("medium", "medium"), ("high", "high")]:
            combo.addItem(label, value)
            if value == (emp.get("effort") or ""):
                combo.setCurrentIndex(combo.count() - 1)
        return combo

    def _on_glass_toggled(self, _state):
        self.cfg["settings"]["glassEffect"] = self.g_glass.isChecked()
        engine.save_config(self.cfg)
        self.window.apply_glass_effect()

    def _save_general(self):
        settings = self.cfg["settings"]
        settings["maxRounds"] = self.g_rounds.value()
        settings["taskTimeoutMs"] = self.g_task_timeout.value() * 60000
        settings["healthTimeoutMs"] = self.g_health_timeout.value() * 1000
        settings["glassEffect"] = self.g_glass.isChecked()
        settings["theme"] = normalize_theme_name(self.g_theme.currentData())
        settings["fontFamily"] = self.g_font.currentData() or ""
        settings["monoFontFamily"] = self.g_mono_font.currentData() or ""
        settings["fontScale"] = _valid_font_scale(
            self.g_font_scale.currentData())
        for role, combo in (("supervisor", self.g_sup_effort),
                            ("executor", self.g_exec_effort)):
            emp = engine.get_employee(
                self.cfg, (self.cfg["roles"].get(role) or {}).get("employeeId"))
            if emp is not None:
                emp["effort"] = combo.currentData()
        engine.save_config(self.cfg)
        apply_theme(resolve_theme_name(self.cfg))
        # macOS 浅色主题标题栏同步切浅色，深色切回深色；
        # Fluent 明暗与原生调色板一并即时刷新，不等重启。
        apply_dark_titlebar(self.window)
        apply_dark_titlebar(self)
        apply_fluent_theme()
        _app = QApplication.instance()
        if _app is not None:
            apply_dark_palette(_app)
        apply_fonts(settings.get("fontFamily"), settings.get("monoFontFamily"),
                    settings.get("fontScale"))
        self.window._applied_glass = None
        self.window.apply_glass_effect()
        QMessageBox.information(
            self, "已保存",
            "通用设置已保存。主题与字体已即时应用到全局样式；"
            "个别已有控件重启后完全一致。")

    # ---- 工位与员工 ----
    def _page_roles(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("工位与员工"))
        lay.addWidget(_dim_label("工位固定、员工可换：下拉即一键换人，旧员工自动进替补队列头部；"
                                 "监工登录/额度出错时自动切替补。顶部药丸下拉是监工/执行的快捷入口。"))
        self._role_combos = {}
        self._fallback_labels = {}
        for role in ("planner", "supervisor", "executor"):
            card = make_card("card")
            clay = QVBoxLayout(card)
            label = (self.cfg["roles"].get(role) or {}).get("label", role)
            clay.addWidget(QLabel(f"{label}工位（{role}）"))
            combo = FComboBox()
            combo.currentIndexChanged.connect(
                lambda _i, r=role: self._on_role_swap(r))
            clay.addWidget(combo)
            fb = _dim_label("")
            clay.addWidget(fb)
            self._role_combos[role] = combo
            self._fallback_labels[role] = fb
            lay.addWidget(card)
        self._refresh_role_page()
        lay.addWidget(QLabel("员工库（健康 / 到期日 / 命令 / 模型 / 思考档）"))
        lay.addWidget(EmployeesPanel(self.window, page))
        lay.addStretch(1)
        return page

    def _refresh_role_page(self):
        for role, combo in self._role_combos.items():
            combo.blockSignals(True)
            combo.clear()
            current = (self.cfg["roles"].get(role) or {}).get("employeeId")
            for emp in self.cfg["employees"]:
                if role != "planner" and emp.get("type") == "manual":
                    continue
                label = emp["name"] + ("" if emp.get("enabled") is not False else "（未启用）")
                combo.addItem(label, emp["id"])
                if emp["id"] == current:
                    combo.setCurrentIndex(combo.count() - 1)
            combo.blockSignals(False)
            fallback = (self.cfg["roles"].get(role) or {}).get("fallback") or []
            self._fallback_labels[role].setText(
                "替补队列：" + (" -> ".join(fallback) if fallback else "无"))

    def _on_role_swap(self, role):
        combo = self._role_combos[role]
        employee_id = combo.currentData()
        current = (self.cfg["roles"].get(role) or {}).get("employeeId")
        if not employee_id or employee_id == current:
            return
        engine.swap_role(self.cfg, role, employee_id)
        engine.save_config(self.cfg)
        self._refresh_role_page()
        self.window.refresh_role_combos()
        self.window.refresh_health_dots()

    # ---- 已归档会话 ----
    def _page_archived(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("已归档会话"))
        lay.addWidget(_dim_label("归档的会话不在左侧列表显示，可在这里恢复、打开查看或删除。"))
        self.archived_list = FListWidget()
        lay.addWidget(self.archived_list, 1)
        row = QHBoxLayout()
        for text, fn in [("打开", self._archived_open),
                         ("恢复", self._archived_restore),
                         ("删除", self._archived_delete),
                         ("刷新", self._refresh_archived)]:
            btn = FButton(text)
            btn.clicked.connect(fn)
            row.addWidget(btn)
        row.addStretch(1)
        lay.addLayout(row)
        return page

    def _refresh_archived(self):
        self.archived_list.clear()
        for status in engine.list_tasks(self.cfg):
            if not status.get("archived"):
                continue
            st = engine.normalize_status(status.get("status"))
            item = QListWidgetItem(
                f"{status.get('title') or status['id']}  ·  "
                f"{STATUS_LABELS.get(st, st)}  ·  {status['id']}")
            item.setData(Qt.UserRole, status["id"])
            self.archived_list.addItem(item)
        if self.archived_list.count() == 0:
            self.archived_list.addItem(QListWidgetItem("（没有已归档会话）"))

    def _archived_selected_id(self):
        item = self.archived_list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _archived_open(self):
        task_id = self._archived_selected_id()
        if task_id:
            self.accept()
            self.window.show_task(task_id)

    def _archived_restore(self):
        task_id = self._archived_selected_id()
        if task_id:
            engine.update_task_meta(self.cfg, task_id, archived=False)
            self._refresh_archived()
            self.window.refresh_tasks()

    def _archived_delete(self):
        task_id = self._archived_selected_id()
        if not task_id:
            return
        ret = QMessageBox.question(
            self, "删除已归档会话",
            "确定删除这个已归档会话吗？任务文件夹会一并删除，不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret == QMessageBox.Yes:
            engine.delete_task(self.cfg, task_id)
            self._refresh_archived()
            self.window.refresh_tasks()

    # ---- MCP 服务器 ----
    def _page_mcp(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("MCP 服务器"))
        lay.addWidget(_dim_label(
            "登记 MCP 服务器后，任务运行时平台会把启用的服务器写进任务目录的 mcp.json，"
            "并在监工提示词里说明。注意：环境变量的值会明文存进 config.json"
            "（该文件已被 .gitignore 排除、不会上传），敏感 Key 建议只填变量引用或用完即删。"))
        self.mcp_list = FListWidget()
        lay.addWidget(self.mcp_list, 1)
        row = QHBoxLayout()
        for text, fn in [("添加", lambda: self._mcp_edit(None)),
                         ("编辑", lambda: self._mcp_edit(self.mcp_list.currentRow())),
                         ("启用/停用", self._mcp_toggle),
                         ("删除", self._mcp_delete)]:
            btn = FButton(text)
            btn.clicked.connect(fn)
            row.addWidget(btn)
        row.addStretch(1)
        lay.addLayout(row)
        self._refresh_mcp()
        return page

    def _refresh_mcp(self):
        self.mcp_list.clear()
        for server in self.cfg.get("mcpServers") or []:
            mark = "启用" if server.get("enabled") is not False else "停用"
            self.mcp_list.addItem(QListWidgetItem(
                f"[{mark}] {server.get('name', '')}  ·  {server.get('command', '')}"))
        if self.mcp_list.count() == 0:
            self.mcp_list.addItem(QListWidgetItem("（还没有 MCP 服务器，点「添加」登记）"))

    def _mcp_edit(self, row):
        servers = self.cfg.setdefault("mcpServers", [])
        existing = servers[row] if row is not None and 0 <= row < len(servers) else {}
        values = dict(existing)
        args = values.get("args") or []
        values["args"] = " ".join(args) if isinstance(args, list) else str(args)
        env = values.get("env")
        values["env"] = engine.format_env_lines(env) if isinstance(env, dict) else str(env or "")
        dialog = _DictEditDialog(self, "MCP 服务器", [
            ("name", "名称", "text", None),
            ("command", "启动命令（如 npx / uvx / 完整路径）", "text", None),
            ("args", "参数（空格分隔）", "text", None),
            ("env", "环境变量（KEY=VALUE，每行一条）", "area", None),
            ("enabled", "启用", "check", None),
        ], values)
        if dialog.exec_() != QDialog.Accepted:
            return
        data = dialog.values()
        if not data["name"] or not data["command"]:
            QMessageBox.warning(self, "还差一点", "名称和启动命令都要填。")
            return
        import shlex
        try:
            data["args"] = shlex.split(data["args"])
        except ValueError:
            data["args"] = data["args"].split()
        data["env"] = engine.parse_env_lines(data["env"])
        if existing:
            servers[row] = data
        else:
            servers.append(data)
        engine.save_config(self.cfg)
        self._refresh_mcp()

    def _mcp_toggle(self):
        row = self.mcp_list.currentRow()
        servers = self.cfg.get("mcpServers") or []
        if 0 <= row < len(servers):
            servers[row]["enabled"] = servers[row].get("enabled") is False
            engine.save_config(self.cfg)
            self._refresh_mcp()

    def _mcp_delete(self):
        row = self.mcp_list.currentRow()
        servers = self.cfg.get("mcpServers") or []
        if 0 <= row < len(servers):
            del servers[row]
            engine.save_config(self.cfg)
            self._refresh_mcp()

    # ---- 连接器 ----
    def _page_connectors(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("连接器"))
        lay.addWidget(_dim_label(
            "本地连接器登记表：记录外部工具/服务的检查命令并可一键测试。"
            "平台不做 OAuth、不保存账号凭证，登录由各工具自己管理；"
            "启用的连接器会写进监工提示词的环境说明。"))
        self.conn_list = FListWidget()
        lay.addWidget(self.conn_list, 1)
        self.conn_result = _dim_label("")
        lay.addWidget(self.conn_result)
        row = QHBoxLayout()
        for text, fn in [("添加", lambda: self._conn_edit(None)),
                         ("编辑", lambda: self._conn_edit(self.conn_list.currentRow())),
                         ("测试", self._conn_test),
                         ("启用/停用", self._conn_toggle),
                         ("删除", self._conn_delete)]:
            btn = FButton(text)
            btn.clicked.connect(fn)
            row.addWidget(btn)
        row.addStretch(1)
        lay.addLayout(row)
        self._refresh_connectors()
        return page

    def _refresh_connectors(self):
        self.conn_list.clear()
        for conn in self.cfg.get("connectors") or []:
            mark = "启用" if conn.get("enabled") else "停用"
            self.conn_list.addItem(QListWidgetItem(
                f"[{mark}] {conn.get('name', '')}  ·  {conn.get('type', 'cli')}  ·  "
                f"{conn.get('checkCommand') or '未配置检查命令'}"))
        if self.conn_list.count() == 0:
            self.conn_list.addItem(QListWidgetItem("（还没有连接器，点「添加」登记）"))

    def _conn_edit(self, row):
        conns = self.cfg.setdefault("connectors", [])
        existing = conns[row] if row is not None and 0 <= row < len(conns) else {}
        dialog = _DictEditDialog(self, "连接器", [
            ("name", "名称", "text", None),
            ("type", "类型", "combo", [("cli", "CLI 工具"), ("api", "API 服务")]),
            ("checkCommand", "健康检查命令（如 gh auth status）", "text", None),
            ("notes", "备注（不要填 Key/密码）", "area", None),
            ("enabled", "启用", "check", None),
        ], dict(existing))
        if dialog.exec_() != QDialog.Accepted:
            return
        data = dialog.values()
        if not data["name"]:
            QMessageBox.warning(self, "还差一点", "名称要填。")
            return
        if existing:
            conns[row] = data
        else:
            conns.append(data)
        engine.save_config(self.cfg)
        self._refresh_connectors()

    def _conn_toggle(self):
        row = self.conn_list.currentRow()
        conns = self.cfg.get("connectors") or []
        if 0 <= row < len(conns):
            conns[row]["enabled"] = not conns[row].get("enabled")
            engine.save_config(self.cfg)
            self._refresh_connectors()

    def _conn_delete(self):
        row = self.conn_list.currentRow()
        conns = self.cfg.get("connectors") or []
        if 0 <= row < len(conns):
            del conns[row]
            engine.save_config(self.cfg)
            self._refresh_connectors()

    def _conn_test(self):
        row = self.conn_list.currentRow()
        conns = self.cfg.get("connectors") or []
        if not (0 <= row < len(conns)):
            return
        conn = conns[row]
        self.conn_result.setText(f"正在测试 {conn.get('name')} …")
        thread = QThread(self)
        worker = Worker(lambda _log: engine.run_connector_check(conn))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)

        def done(result):
            mark = "正常" if result["ok"] else ("未知" if result["ok"] is None else "异常")
            self.conn_result.setText(f"{conn.get('name')}：{mark}（{result['detail']}）")

        worker.done.connect(done)
        worker.failed.connect(lambda e: self.conn_result.setText(f"测试出错: {e}"))
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        self._thread = thread
        self._worker = worker
        thread.start()

    # ---- 浏览器 ----
    def _page_browser(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("浏览器"))
        lay.addWidget(_dim_label("浏览器偏好会写进每次任务的监工提示词环境说明，"
                                 "员工需要打开网页时按这个来。"))
        browser = self.cfg.get("browser") or {}
        lay.addWidget(QLabel("浏览器选择"))
        self.b_choice = FComboBox()
        for value, label in [("system", "系统默认"), ("chrome", "Google Chrome"),
                             ("edge", "Microsoft Edge"), ("custom", "自定义路径")]:
            self.b_choice.addItem(label, value)
            if value == (browser.get("choice") or "system"):
                self.b_choice.setCurrentIndex(self.b_choice.count() - 1)
        lay.addWidget(self.b_choice)
        lay.addWidget(QLabel("浏览器可执行文件路径（自定义时填）"))
        path_row = QHBoxLayout()
        self.b_path = FLineEdit(browser.get("executablePath", ""))
        browse = FButton("浏览…")
        browse.clicked.connect(lambda: self._browse_file(self.b_path))
        path_row.addWidget(self.b_path, 1)
        path_row.addWidget(browse)
        lay.addLayout(path_row)
        self.b_headless = FSwitch("无头模式（headless，不显示浏览器窗口）")
        self.b_headless.setChecked(bool(browser.get("headless")))
        lay.addWidget(self.b_headless)
        lay.addWidget(QLabel("用户数据目录 user-data-dir（可选，留空用默认）"))
        dir_row = QHBoxLayout()
        self.b_user_dir = FLineEdit(browser.get("userDataDir", ""))
        browse_dir = FButton("浏览…")
        browse_dir.clicked.connect(lambda: self._browse_dir(self.b_user_dir))
        dir_row.addWidget(self.b_user_dir, 1)
        dir_row.addWidget(browse_dir)
        lay.addLayout(dir_row)
        save = FPrimaryButton("保存浏览器设置")
        save.setObjectName("runBtn")
        save.clicked.connect(self._save_browser)
        lay.addWidget(save)
        lay.addStretch(1)
        return page

    def _browse_file(self, edit):
        path, _ = QFileDialog.getOpenFileName(self, "选择浏览器可执行文件")
        if path:
            edit.setText(path)

    def _browse_dir(self, edit):
        path = QFileDialog.getExistingDirectory(self, "选择目录")
        if path:
            edit.setText(path)

    def _save_browser(self):
        self.cfg["browser"] = {
            "choice": self.b_choice.currentData(),
            "executablePath": self.b_path.text().strip(),
            "headless": self.b_headless.isChecked(),
            "userDataDir": self.b_user_dir.text().strip(),
        }
        engine.save_config(self.cfg)
        QMessageBox.information(self, "已保存", "浏览器设置已保存，下次任务生效。")

    # ---- 数据管理 ----
    def _page_data(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("数据管理"))
        self.data_stats_label = _dim_label("")
        lay.addWidget(self.data_stats_label)
        buttons = [
            ("打开任务文件夹", self._data_open_folder),
            ("导出全部任务（zip）", self._data_export_tasks),
            ("清空已归档会话", self._data_clear_archived),
            ("导出配置", self._data_export_config),
            ("导入配置", self._data_import_config),
            ("刷新统计", self._refresh_data_stats),
        ]
        for text, fn in buttons:
            btn = FButton(text)
            btn.clicked.connect(fn)
            lay.addWidget(btn)
        lay.addWidget(_dim_label("配置导出包含员工/MCP/连接器/浏览器等全部设置；"
                                 "API Key 不在配置里（只存环境变量名），可放心备份。"))
        lay.addStretch(1)
        self.data_stats_label.setText("正在统计目录占用…")
        return page

    def _refresh_data_stats(self):
        if self._data_stats_loading:
            return
        self._data_stats_loading = True
        self.data_stats_label.setText("正在统计目录占用…")
        cfg = self.cfg

        def done(stats):
            self._data_stats_loading = False
            self.data_stats_label.setText(
                f"任务目录：{stats['tasksDir']}\n"
                f"会话总数 {stats['total']}（活跃 {stats['active']} · 已归档 {stats['archived']}）"
                f" · 占用 {stats['sizeMB']} MB")

        def fail(err):
            self._data_stats_loading = False
            self.data_stats_label.setText(f"统计失败：{err}")

        self._run_bg(lambda _log: engine.data_stats(cfg), done, fail)

    def _data_open_folder(self):
        root = engine.tasks_root(self.cfg)
        root.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(root))  # noqa: S606 - 打开本地任务文件夹
        else:
            QMessageBox.information(self, "任务文件夹", str(root))

    def _data_export_tasks(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出全部任务", "agent-loop-tasks.zip", "Zip 文件 (*.zip)")
        if not path:
            return
        self.data_stats_label.setText("正在导出任务到 zip…")
        cfg = self.cfg

        def done(count):
            self._refresh_data_stats()
            QMessageBox.information(self, "导出完成", f"已导出 {count} 个文件到 {path}")

        def fail(err):
            self._refresh_data_stats()
            QMessageBox.warning(self, "导出失败", f"导出失败：{err}")

        self._run_bg(lambda _log: engine.export_tasks_zip(cfg, path), done, fail)

    def _data_clear_archived(self):
        archived_count = sum(1 for t in engine.list_tasks(self.cfg) if t.get("archived"))
        if archived_count == 0:
            QMessageBox.information(self, "清空已归档", "没有已归档会话。")
            return
        ret = QMessageBox.question(
            self, "清空已归档会话",
            f"确定删除全部 {archived_count} 个已归档会话吗？不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret == QMessageBox.Yes:
            n = engine.clear_archived(self.cfg)
            self._refresh_data_stats()
            if self._archived_loaded:
                self._refresh_archived()
            self.window.refresh_tasks()
            QMessageBox.information(self, "已清空", f"已删除 {n} 个已归档会话。")

    def _data_export_config(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出配置", "agent-loop-config.json", "JSON 文件 (*.json)")
        if path:
            engine.export_config(self.cfg, path)
            QMessageBox.information(self, "导出完成", f"配置已导出到 {path}")

    def _data_import_config(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入配置", "", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            cfg = engine.import_config(path)
        except Exception as err:  # noqa: BLE001
            QMessageBox.warning(self, "导入失败", f"配置文件不合法：{err}")
            return
        ret = QMessageBox.question(
            self, "导入配置", "导入会覆盖当前全部设置（员工/工位/MCP/连接器等），确定吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        self.window.cfg = cfg
        self.cfg = cfg
        engine.save_config(cfg)
        self.window.refresh_role_combos()
        self.window.refresh_tasks()
        self.window.refresh_health_dots()
        self.window.apply_glass_effect()
        QMessageBox.information(self, "导入完成", "配置已导入并生效，设置窗口将关闭。")
        self.accept()

    # ---- 安全与权限 ----
    def _page_safety(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("安全与权限"))
        safety = self.cfg.get("safety") or {}
        self.s_forbid_delete = FSwitch("禁止员工删除文件（写进监工提示词安全规则）")
        self.s_forbid_delete.setChecked(safety.get("forbidDelete", True) is not False)
        lay.addWidget(self.s_forbid_delete)
        self.s_confirm = FSwitch("运行任务前先确认")
        self.s_confirm.setChecked(bool(safety.get("confirmBeforeRun")))
        lay.addWidget(self.s_confirm)
        lay.addWidget(_dim_label(
            "固定规则（不可关闭）：任务只能在自己的任务文件夹内工作；"
            "所有子进程都有超时；API Key 只从环境变量读取、绝不写入配置或日志；"
            "删除会话需弹窗确认，正在运行的任务不可删除。"))
        save = FPrimaryButton("保存安全设置")
        save.setObjectName("runBtn")
        save.clicked.connect(self._save_safety)
        lay.addWidget(save)
        lay.addStretch(1)
        return page

    def _save_safety(self):
        self.cfg["safety"] = {
            "forbidDelete": self.s_forbid_delete.isChecked(),
            "confirmBeforeRun": self.s_confirm.isChecked(),
        }
        engine.save_config(self.cfg)
        QMessageBox.information(self, "已保存", "安全设置已保存，下次任务生效。")

    # ---- 关于 ----
    def _page_about(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(8)
        lay.addWidget(_section_title("关于"))
        lay.addWidget(QLabel(f"三 Agent 闭环平台 v{engine.APP_VERSION}"))
        lay.addWidget(_dim_label(
            "你当老板：规划写派活单与验收单，监工派活并逐条验收打回，执行员工干活。\n"
            "工位固定、员工可换，会员到期一键换人，监工额度出错自动切替补。"))
        roles_text = []
        for role in ("planner", "supervisor", "executor"):
            info = self.cfg["roles"].get(role) or {}
            emp = engine.get_employee(self.cfg, info.get("employeeId")) or {}
            roles_text.append(f"{info.get('label', role)}：{emp.get('name', info.get('employeeId'))}")
        lay.addWidget(_dim_label("当前阵容\n" + "\n".join(roles_text)))
        link = QLabel('<a href="https://github.com/YCLDOL/AgentLoopPlatform">'
                      'GitHub 仓库：github.com/YCLDOL/AgentLoopPlatform</a>')
        link.setOpenExternalLinks(True)
        lay.addWidget(link)
        lay.addStretch(1)
        return page


def _quota_bar(fraction, height=8, start_fraction=None):
    """额度条：accent 正常、<25% 琥珀、<10% 红；数值带过渡动画。

    Fluent 版用 ProgressBar（自带动画填充，状态色走 setCustomBarColor，
    没有该 API 就退回主题色）；回退版用原生 QProgressBar + QSS，
    动画统一用 QPropertyAnimation 驱动 value，从上次值滑到新值。
    """
    fraction = max(0.0, min(1.0, fraction))
    bar = FProgressBar()
    bar.setRange(0, 1000)
    if hasattr(bar, "setTextVisible"):
        bar.setTextVisible(False)
    bar.setFixedHeight(height)
    color = RED if fraction < 0.10 else (AMBER if fraction < 0.25 else ACCENT)
    if FLUENT:
        if hasattr(bar, "setCustomBarColor"):
            from PyQt5.QtGui import QColor
            try:
                bar.setCustomBarColor(QColor(color), QColor(color))
            except Exception:  # noqa: BLE001 - 颜色 API 差异不影响显示
                pass
    else:
        bar.setStyleSheet(
            f"QProgressBar {{ background: {SECONDARY}; border: none; border-radius: 999px; }}"
            f"QProgressBar::chunk {{ background: {color}; border-radius: 999px; }}")
    start = 0.0 if start_fraction is None else max(0.0, min(1.0, start_fraction))
    bar.setValue(int(start * 1000))
    if start != fraction:
        anim = QPropertyAnimation(bar, b"value", bar)
        anim.setDuration(250)
        anim.setStartValue(int(start * 1000))
        anim.setEndValue(int(fraction * 1000))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.start(QPropertyAnimation.DeleteWhenStopped)
    return bar


def _reset_countdown(reset_time):
    """ISO 时间 -> 「4小时59分后重置」式倒计时；解析不了返回空串。"""
    if not reset_time:
        return ""
    try:
        from datetime import datetime, timezone
        target = datetime.fromisoformat(str(reset_time).replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        seconds = int((target - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return ""
    if seconds <= 0:
        return "已到重置时间"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天{hours}小时后重置"
    if hours:
        return f"{hours}小时{minutes}分后重置"
    return f"{max(1, minutes)}分后重置"


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().deleteLater()
        elif item.layout():
            _clear_layout(item.layout())


class QuotaPanel(QFrame):
    """员工额度监看卡片：主区顶部栏下方、消息流上方，可收起。

    模型配额页：agy usage 的分组额度条 + WorkBuddy 卡（无额度 API，
    只报模型与健康，不编数字）。概览页：本地 usage rollup 聚合统计。
    """

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.setObjectName("quotaPanel")
        self._groups = []
        self._overview = None
        self._error = ""
        self._updated_at = ""
        self._bar_prev = {}      # 额度条上次值，刷新时从旧值滑到新值
        self._collapse_anim = None
        self._quota_dirty = True
        self._overview_dirty = True

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_LG, SP_MD, SP_LG, SP_LG)
        lay.setSpacing(SP_MD)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.title_btn = FButton("员工额度")
        self.title_btn.setObjectName("quotaTitle")
        self.title_btn.setToolTip("点击收起 / 展开")
        self.title_btn.clicked.connect(self.toggle_collapsed)
        header.addWidget(self.title_btn)

        self.tab_btns = []
        self.segmented = None
        if FLUENT:
            # Fluent 分段页签（自带滑动指示动画）
            self.segmented = style_segmented(SegmentedWidget())
            self.segmented.addItem("overview", "概览",
                                   lambda: self.select_tab(0))
            self.segmented.addItem("quota", "模型配额",
                                   lambda: self.select_tab(1))
            header.addWidget(self.segmented)
        else:
            for idx, label in enumerate(("概览", "模型配额")):
                btn = FButton(label)
                btn.setObjectName("quotaTab")
                btn.setCheckable(True)
                btn.clicked.connect(lambda _checked, i=idx: self.select_tab(i))
                self.tab_btns.append(btn)
                header.addWidget(btn)

        self.status_label = QLabel("")
        self.status_label.setObjectName("dim")
        header.addWidget(self.status_label)
        header.addStretch(1)
        self.refresh_btn = FButton("刷新")
        self.refresh_btn.setObjectName("quotaSmallBtn")
        self.refresh_btn.clicked.connect(lambda: self.window.refresh_quota())
        header.addWidget(self.refresh_btn)
        self.collapse_btn = FButton("收起")
        self.collapse_btn.setObjectName("quotaSmallBtn")
        self.collapse_btn.clicked.connect(self.toggle_collapsed)
        header.addWidget(self.collapse_btn)
        lay.addLayout(header)

        self.body = QStackedWidget()
        self.overview_page = QWidget()
        self.overview_layout = QVBoxLayout(self.overview_page)
        self.overview_layout.setContentsMargins(0, 0, 0, 0)
        self.overview_layout.setSpacing(8)
        self.quota_page = QWidget()
        self.quota_layout = QVBoxLayout(self.quota_page)
        self.quota_layout.setContentsMargins(0, 0, 0, 0)
        self.quota_layout.setSpacing(8)
        self.body.addWidget(self.overview_page)
        self.body.addWidget(self.quota_page)
        lay.addWidget(self.body)

        self.select_tab(1)  # 默认模型配额
        collapsed = (window.cfg.get("settings") or {}).get("quotaPanelCollapsed") is True
        self._apply_collapsed(collapsed)
        if not collapsed:
            self._ensure_tab_rendered(1)

    def _ensure_tab_rendered(self, index):
        if index == 1 and self._quota_dirty:
            self._quota_dirty = False
            self._render_quota()
        elif index == 0 and self._overview_dirty:
            self._overview_dirty = False
            self._render_overview()

    # ---------- 折叠 / 页签 ----------
    def _apply_collapsed(self, collapsed, animate=False):
        self.collapse_btn.setText("展开" if collapsed else "收起")
        if not animate:
            self.body.setMaximumHeight(16777215)
            self.body.setVisible(not collapsed)
            return
        try:
            self._apply_collapsed_anim(collapsed)
        except Exception as exc:  # noqa: BLE001 - 动画失败回退无动画
            log_crash(type(exc), exc, exc.__traceback__, "quota-collapse")
            self._collapse_anim = None
            self.body.setMaximumHeight(16777215)
            self.body.setVisible(not collapsed)

    def _apply_collapsed_anim(self, collapsed):
        if self._collapse_anim is not None:
            try:
                self._collapse_anim.stop()
            except RuntimeError:  # DeleteWhenStopped 后引用已失效
                pass
            self._collapse_anim = None
        if collapsed:
            start = self.body.height()
            anim = QPropertyAnimation(self.body, b"maximumHeight", self)
            anim.setDuration(220)
            anim.setStartValue(start)
            anim.setEndValue(0)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.finished.connect(self._collapse_anim_done)
        else:
            self._ensure_tab_rendered(self.body.currentIndex())
            self.body.setVisible(True)
            self.body.setMaximumHeight(0)
            target = self.body.sizeHint().height()
            anim = QPropertyAnimation(self.body, b"maximumHeight", self)
            anim.setDuration(220)
            anim.setStartValue(0)
            anim.setEndValue(target)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.finished.connect(self._expand_anim_done)
        self._collapse_anim = anim
        anim.start(QPropertyAnimation.DeleteWhenStopped)

    def _collapse_anim_done(self):
        self._collapse_anim = None
        try:
            self.body.setVisible(False)
        except RuntimeError:
            pass

    def _expand_anim_done(self):
        self._collapse_anim = None
        try:
            self.body.setMaximumHeight(16777215)
        except RuntimeError:
            pass

    def _panel_error(self, exc, layout=None):
        """额度面板内部异常：写 crash.log + 面板显示错误，不拖死程序。"""
        log_crash(type(exc), exc, exc.__traceback__, "quota-panel")
        try:
            self.status_label.setText(f"额度面板出错：{exc}")
            if layout is not None:
                _clear_layout(layout)
                note = QLabel(f"额度面板渲染出错（{type(exc).__name__}: "
                              f"{exc}），详情见 crash.log。点「刷新」重试。")
                note.setObjectName("dim")
                note.setWordWrap(True)
                layout.addWidget(note)
        except Exception:  # noqa: BLE001 - 错误展示本身也不能抛
            pass

    def toggle_collapsed(self):
        try:
            self._toggle_collapsed_impl()
        except Exception as exc:  # noqa: BLE001 - 面板异常不拖死程序
            self._panel_error(exc)

    def _toggle_collapsed_impl(self):
        collapsed = self.body.isVisible()
        self._apply_collapsed(collapsed, animate=True)
        cfg = self.window.cfg
        cfg.setdefault("settings", {})["quotaPanelCollapsed"] = collapsed
        try:
            engine.save_config(cfg)
        except OSError:
            pass

    def select_tab(self, index):
        try:
            self._select_tab_impl(index)
        except Exception as exc:  # noqa: BLE001 - 面板异常不拖死程序
            self._panel_error(
                exc, self.quota_layout if index == 1
                else self.overview_layout)

    def _select_tab_impl(self, index):
        self.body.setCurrentIndex(index)
        # QStackedWidget 默认按最高页占高；让非当前页不参与高度计算，
        # 免得模型配额页被概览页撑出一大块空白。
        for i, page in enumerate((self.overview_page, self.quota_page)):
            policy = QSizePolicy.Preferred if i == index else QSizePolicy.Ignored
            page.setSizePolicy(QSizePolicy.Preferred, policy)
        self.body.adjustSize()
        for i, btn in enumerate(self.tab_btns):
            btn.setChecked(i == index)
        if self.segmented is not None:
            try:
                self.segmented.setCurrentItem(
                    "overview" if index == 0 else "quota")
            except Exception:  # noqa: BLE001
                pass
        if index == 1 and not self._groups and not self._error:
            self.status_label.setText("正在读取额度…")
        if self.body.isVisible():
            self._ensure_tab_rendered(index)
            # 不再对 QStackedWidget 做 fade_in（Fluent+图形效果嫌疑点）

    # ---------- 数据入口 ----------
    def set_loading(self, loading):
        self.refresh_btn.setEnabled(not loading)
        self.refresh_btn.setText("刷新中…" if loading else "刷新")
        if loading and not self._groups:
            self.status_label.setText("正在读取额度…")

    def set_data(self, quota, overview):
        try:
            self._set_data_impl(quota, overview)
        except Exception as exc:  # noqa: BLE001 - 面板异常不拖死程序
            self._panel_error(exc, self.quota_layout)

    def _set_data_impl(self, quota, overview):
        from datetime import datetime
        self._overview = overview
        if quota.get("ok"):
            self._groups = quota.get("groups") or []
            self._error = ""
            self._updated_at = datetime.now().strftime("%H:%M")
            self.status_label.setText(f"更新于 {self._updated_at}")
        else:
            self._error = quota.get("error") or "刷新失败"
            if self._groups:
                self.status_label.setText(
                    f"刷新失败 · 显示 {self._updated_at or '上次'} 的数据")
            else:
                self.status_label.setText("刷新失败")
        self._quota_dirty = True
        self._overview_dirty = True
        if self.body.isVisible():
            self._ensure_tab_rendered(self.body.currentIndex())

    def refresh_workbuddy(self):
        self._quota_dirty = True
        if self.body.isVisible() and self.body.currentIndex() == 1:
            self._ensure_tab_rendered(1)

    # ---------- 模型配额页 ----------
    def _workbuddy_card(self):
        cfg = self.window.cfg
        emp_id = (cfg.get("roles", {}).get("executor") or {}).get("employeeId") or ""
        emp = engine.get_employee(cfg, emp_id) or {}
        ok = self.window.health_cache.get(emp_id, (None, ""))[0]
        color = GREEN if ok else (RED if ok is False else GRAY)
        health_text = "健康" if ok else ("异常" if ok is False else "未检查")

        card = make_card("quotaCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(SP_LG, SP_MD, SP_LG, SP_MD)
        lay.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(dot_label(color))
        title = QLabel(ROLE_SHORT.get(emp_id, emp.get("name") or "执行员工"))
        title.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(13)}px; font-weight: bold; background: transparent;")
        head.addWidget(title)
        head.addStretch(1)
        state = QLabel(health_text)
        state_color = GREEN_TEXT if ok else (RED_TEXT if ok is False else TEXT_DIM)
        state.setStyleSheet(
            f"color: {state_color}; font-family: {FONT_MONO}; font-size: {scaled_font_px(11)}px; "
            "font-weight: bold; background: transparent;")
        head.addWidget(state)
        lay.addLayout(head)
        model = QLabel(f"模型 {emp.get('model') or '未配置'}")
        model.setObjectName("dim")
        lay.addWidget(model)
        note = QLabel("额度需在 WorkBuddy 内查看")
        note.setStyleSheet(f"color: {TEXT_DIM}; font-size: {scaled_font_px(12)}px; background: transparent;")
        lay.addWidget(note)
        lay.addStretch(1)
        return card

    def _group_card(self, group):
        card = make_card("quotaCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(SP_LG, SP_MD, SP_LG, SP_MD)
        lay.setSpacing(8)
        title = QLabel(group.get("name") or "模型配额")
        title.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(13)}px; font-weight: bold; background: transparent;")
        lay.addWidget(title)
        labels = {"5h": "5 小时窗口", "weekly": "周配额"}
        for bucket in group.get("buckets") or []:
            fraction = bucket.get("remainingFraction") or 0
            row = QHBoxLayout()
            row.setSpacing(8)
            lab = QLabel(labels.get(bucket.get("window"), bucket.get("window") or "配额"))
            lab.setObjectName("dim")
            row.addWidget(lab)
            row.addStretch(1)
            pct = QLabel(f"{fraction * 100:.0f}%" if fraction >= 0.1
                         else f"{fraction * 100:.1f}%")
            pct.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(20)}px; font-weight: bold; background: transparent;")
            row.addWidget(pct)
            countdown = _reset_countdown(bucket.get("resetTime"))
            if countdown:
                cd = QLabel(countdown)
                cd.setObjectName("dim")
                row.addWidget(cd)
            lay.addLayout(row)
            key = f"{group.get('name')}:{bucket.get('window')}"
            lay.addWidget(_quota_bar(fraction,
                                     start_fraction=self._bar_prev.get(key)))
            self._bar_prev[key] = fraction
        lay.addStretch(1)
        return card

    def _render_quota(self):
        try:
            self._render_quota_impl()
        except Exception as exc:  # noqa: BLE001 - 面板异常不拖死程序
            self._panel_error(exc, self.quota_layout)

    def _render_quota_impl(self):
        _clear_layout(self.quota_layout)
        grid = QGridLayout()
        grid.setSpacing(SP_MD)
        cards = [self._group_card(g) for g in self._groups]
        cards.append(self._workbuddy_card())
        cols = min(3, max(1, len(cards)))
        for i, card in enumerate(cards):
            grid.addWidget(card, i // cols, i % cols)
        for col in range(cols):
            grid.setColumnStretch(col, 1)
        self.quota_layout.addLayout(grid)
        if not self._groups:
            note = QLabel(
                f"暂未读到反重力额度（{self._error}）。点「刷新」重试；"
                "agy 未登录或网络不通时读不到。" if self._error
                else "正在读取反重力额度…")
            note.setObjectName("dim")
            note.setWordWrap(True)
            self.quota_layout.addWidget(note)

    # ---------- 概览页 ----------
    def _stat_card(self, label, value, sub=""):
        card = make_card("quotaCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(SP_LG, SP_MD, SP_LG, SP_MD)
        lay.setSpacing(SP_XS)
        lab = QLabel(label)
        lab.setObjectName("dim")
        lay.addWidget(lab)
        val = QLabel(str(value))
        val.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(20)}px; font-weight: bold; background: transparent;")
        val.setWordWrap(True)
        lay.addWidget(val)
        if sub:
            sub_lab = QLabel(sub)
            sub_lab.setObjectName("dim")
            lay.addWidget(sub_lab)
        return card

    def _render_overview(self):
        try:
            self._render_overview_impl()
        except Exception as exc:  # noqa: BLE001 - 面板异常不拖死程序
            self._panel_error(exc, self.overview_layout)

    def _render_overview_impl(self):
        _clear_layout(self.overview_layout)
        data = self._overview
        if not data or not data.get("available"):
            note = QLabel("暂无本地用量统计（未找到 Antigravity usage 缓存，"
                          "用反重力跑过会话后这里会显示会话数与 Token 用量）。")
            note.setObjectName("dim")
            note.setWordWrap(True)
            self.overview_layout.addWidget(note)
            return
        stats = [
            ("会话数", data["sessions"], ""),
            ("调用数", data["calls"], ""),
            ("Token 总量", engine.format_token_count(data["totalTokens"]),
             f"入 {engine.format_token_count(data['inputTokens'])} · "
             f"出 {engine.format_token_count(data['outputTokens'])}"),
            ("活跃天数", data["activeDays"], ""),
            ("缓存命中率", f"{data['cacheHitRate'] * 100:.1f}%", "仅本地"),
            ("最常用模型", data["topModel"] or "-", ""),
        ]
        grid = QGridLayout()
        grid.setSpacing(SP_MD)
        for i, (label, value, sub) in enumerate(stats):
            grid.addWidget(self._stat_card(label, value, sub), i // 3, i % 3)
        for col in range(3):
            grid.setColumnStretch(col, 1)
        self.overview_layout.addLayout(grid)

        for row_data in (data.get("models") or [])[:5]:
            row = QHBoxLayout()
            row.setSpacing(8)
            name = QLabel(row_data["name"])
            name.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(12)}px; background: transparent;")
            name.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            name.setMinimumWidth(scaled_font_px(190))
            name.setToolTip(row_data["name"])
            row.addWidget(name)
            detail = QLabel(
                f"{engine.format_token_count(row_data['inputTokens'])} 入 · "
                f"{engine.format_token_count(row_data['outputTokens'])} 出 · "
                f"{row_data['cacheHitRate'] * 100:.0f}% 缓存")
            detail.setObjectName("dim")
            row.addWidget(detail)
            row.addStretch(1)
            share = QLabel(f"{row_data['share'] * 100:.1f}%")
            share.setStyleSheet(f"color: {TEXT}; font-family: {FONT_MONO}; font-size: {scaled_font_px(13)}px; font-weight: bold; background: transparent;")
            row.addWidget(share)
            self.overview_layout.addLayout(row)
            key = f"model:{row_data['name']}"
            self.overview_layout.addWidget(_quota_bar(
                row_data["share"], height=6,
                start_fraction=self._bar_prev.get(key)))
            self._bar_prev[key] = row_data["share"]


class MainSplitterHandle(QSplitterHandle):
    """左右分隔手柄：命中区 6px，视觉 1px 发丝线，悬停/拖动变 accent。

    不用默认 grip（生硬的凸点），只画一条细线，和扁平深色令牌一致。
    """

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self._hover = False
        self.setCursor(Qt.SplitHCursor)

    def enterEvent(self, event):
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        if self._hover:
            painter.fillRect(self.rect().center().x(), 0, 2,
                             self.height(), QColor(ACCENT))
        else:
            painter.fillRect(self.rect().center().x(), 0, 1,
                             self.height(), QColor(BORDER))
        painter.end()


class MainSplitter(QSplitter):
    """主窗口左右分栏：侧栏（会话管理）↔ 主区（任务进程），可拖动缩放。"""

    def createHandle(self):
        return MainSplitterHandle(self.orientation(), self)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        engine.ensure_config()
        self.cfg = engine.load_config()
        _settings = self.cfg.setdefault("settings", {})
        _settings["theme"] = normalize_theme_name(_settings.get("theme"))
        _settings.setdefault("fontFamily", "")
        _settings.setdefault("monoFontFamily", "")
        _settings.setdefault("fontScale", 1.0)
        apply_theme(resolve_theme_name(self.cfg))
        apply_fonts(_settings.get("fontFamily"),
                    _settings.get("monoFontFamily"),
                    _settings.get("fontScale"))
        try:
            engine.reconcile_tasks(self.cfg)
        except Exception:
            pass
        self.health_cache = {}   # employeeId -> (ok, detail)
        self.current_task_id = None
        self._refreshing = False
        self._thread = None
        self._worker = None
        self._running = False
        self._quota_thread = None
        self._quota_worker = None
        self._quota_refreshing = False
        self._bulk_messages = 0   # >0 时批量加载消息，不逐条淡入
        self._msg_last_role = None
        self._msg_last_body = None
        self._msg_last_lines = 0
        self._pending_logs = []
        self._log_flush_timer = QTimer(self)
        self._log_flush_timer.setSingleShot(True)
        self._log_flush_timer.setInterval(50)
        self._log_flush_timer.timeout.connect(self._flush_pending_logs)
        self._tasks_sig = None    # tasks 目录签名，外部变更轮询用
        self._viewed_task_sig = None  # 当前查看任务 status/log 签名
        self._pipeline_dots = []  # 流水线健康点，运行时脉冲
        self._pulse_on = False
        self._applied_glass = None

        self.setWindowTitle("三 Agent 闭环平台")
        self.resize(1180, 760)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        # 左右可拖动分栏：交界线左右拉动缩放侧栏/主区，宽度持久化。
        self.splitter = MainSplitter(Qt.Horizontal)
        self.splitter.setObjectName("mainSplitter")
        self.splitter.setHandleWidth(6)  # 命中区宽，视觉仍是 1px 细线
        self.splitter.setChildrenCollapsible(False)
        sidebar = self._build_sidebar()
        main_area = self._build_main()
        main_area.setMinimumWidth(480)
        self.splitter.addWidget(sidebar)
        self.splitter.addWidget(main_area)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        saved_width = (self.cfg.get("settings") or {}).get("sidebarWidth")
        try:
            sidebar_width = int(saved_width)
        except (TypeError, ValueError):
            sidebar_width = 264
        sidebar_width = max(200, min(480, sidebar_width))
        self._restoring_splitter = True
        self.splitter.setSizes([sidebar_width, 1180 - sidebar_width])
        self._restoring_splitter = False
        # 拖动时防抖落盘，避免 splitterMoved 高频写 config。
        self._splitter_save_timer = QTimer(self)
        self._splitter_save_timer.setSingleShot(True)
        self._splitter_save_timer.setInterval(400)
        self._splitter_save_timer.timeout.connect(self._save_sidebar_width)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)
        root.addWidget(self.splitter)
        self.setCentralWidget(central)

        self.refresh_role_combos()
        self.refresh_tasks()
        self.apply_glass_effect()
        self.on_new_task()
        # 后台健康检查与额度刷新延后到首帧渲染后发起，让主窗口秒开。
        QTimer.singleShot(50, self.refresh_health)
        QTimer.singleShot(80, self.refresh_quota)
        self._quota_timer = QTimer(self)
        self._quota_timer.timeout.connect(self.refresh_quota)
        self._quota_timer.start(10 * 60 * 1000)  # 每 10 分钟自动刷新额度
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(650)
        self._pulse_timer.timeout.connect(self._pulse_dots)
        # 仅在任务运行时启停脉冲定时器，空闲零重绘开销。
        # 外部（SSH/引擎/另一进程）新建或运行任务时，侧栏自动跟上，
        # 不用重启 GUI。签名不变不重建，避免闪烁。
        self._tasks_poll_timer = QTimer(self)
        self._tasks_poll_timer.timeout.connect(self._poll_external_tasks)
        self._tasks_poll_timer.start(3000)

    def changeEvent(self, event):
        super().changeEvent(event)
        # 窗口重新激活时立刻同步一次，不等下一个 3 秒轮询。
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self._poll_external_tasks()

    # ---------- 布局 ----------
    def _build_sidebar(self):
        side = QFrame()
        side.setObjectName("sidebar")
        side.setMinimumWidth(200)
        side.setMaximumWidth(480)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(SP_MD, SP_LG, SP_MD, SP_LG)
        lay.setSpacing(SP_SM)

        title = QLabel("三 Agent 闭环")
        title.setObjectName("appTitle")
        lay.addWidget(title)

        # 签名元素：三工位流水线。谁在岗、健康如何，一眼看清；
        # 换人在顶部下拉或设置「工位与员工」。
        self.pipeline_box = QVBoxLayout()
        self.pipeline_box.setSpacing(4)
        lay.addLayout(self.pipeline_box)

        new_btn = FPrimaryButton("+  新建任务")
        new_btn.setObjectName("runBtn")
        new_btn.clicked.connect(self.on_new_task)
        lay.addWidget(new_btn)

        hist = QLabel("任务")
        hist.setObjectName("sidebarSection")
        _hist_font = hist.font()
        _hist_font.setLetterSpacing(QFont.AbsoluteSpacing, 1.2)
        hist.setFont(_hist_font)
        lay.addWidget(hist)
        self.task_list = FListWidget()
        self.task_list.setSpacing(2)  # 项间距 2px，胶囊选中不贴边
        self.task_list.currentItemChanged.connect(self.on_task_selected)
        self.task_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.task_list.customContextMenuRequested.connect(self.on_task_context_menu)
        lay.addWidget(self.task_list, 1)

        self.attention_btn = FButton("0 个任务 · 0 个需要你")
        self.attention_btn.setObjectName("attentionBar")
        self.attention_btn.clicked.connect(self._jump_needs_you)
        lay.addWidget(self.attention_btn)
        settings_btn = FButton("设置")
        settings_btn.setObjectName("settingsBtn")
        settings_btn.clicked.connect(lambda: self.open_settings())
        lay.addWidget(settings_btn)
        return side

    def _on_splitter_moved(self, _pos, _index):
        if getattr(self, "_restoring_splitter", False):
            return
        self._splitter_save_timer.start()  # 防抖：停拖 400ms 后落盘

    def _save_sidebar_width(self):
        width = self.splitter.sizes()[0]
        width = max(200, min(480, width))
        settings = self.cfg.setdefault("settings", {})
        if settings.get("sidebarWidth") != width:
            settings["sidebarWidth"] = width
            try:
                engine.save_config(self.cfg)
            except Exception:  # noqa: BLE001 - 落盘失败不影响拖动
                pass

    def _build_main(self):
        main = QWidget()
        main.setObjectName("mainArea")
        lay = QVBoxLayout(main)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        top = QHBoxLayout()
        self.task_title = QLabel("新任务")
        self.task_title.setFont(mono_font(15, bold=True))
        top.addWidget(self.task_title)
        top.addStretch(1)
        sup_lab = QLabel("监工"); sup_lab.setObjectName("sectionLabel")
        top.addWidget(sup_lab)
        self.sup_combo = FComboBox()
        self.sup_combo.currentIndexChanged.connect(
            lambda _i: self.on_swap("supervisor", self.sup_combo))
        top.addWidget(self.sup_combo)
        exec_lab = QLabel("执行"); exec_lab.setObjectName("sectionLabel")
        top.addWidget(exec_lab)
        self.exec_combo = FComboBox()
        self.exec_combo.currentIndexChanged.connect(
            lambda _i: self.on_swap("executor", self.exec_combo))
        top.addWidget(self.exec_combo)
        health_btn = FButton("检查员工健康")
        health_btn.clicked.connect(self.refresh_health)
        top.addWidget(health_btn)
        lay.addLayout(top)

        # 员工额度监看（把消息流往下挤，可收起）
        self.quota_panel = QuotaPanel(self)
        lay.addWidget(self.quota_panel)

        # 详情视图切换：工位视图（默认）/ 日志视图（原样保留）
        view_row = QHBoxLayout()
        view_row.setSpacing(8)
        self._view_btns = []
        for idx, label in enumerate(("工位视图", "日志视图")):
            btn = FButton(label)
            btn.setObjectName("viewTabBtn")
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.clicked.connect(lambda _c=False, i=idx: self._set_detail_view(i))
            self._view_btns.append(btn)
            view_row.addWidget(btn)
        view_row.addStretch(1)
        self.heartbeat_label = QLabel("最后心跳 —")
        self.heartbeat_label.setObjectName("dim")
        self.heartbeat_label.setFont(mono_font(11))
        view_row.addWidget(self.heartbeat_label)
        lay.addLayout(view_row)
        lay.addWidget(self._build_approval_banner())
        lay.addWidget(self._build_blocked_banner())
        self.detail_stack = QStackedWidget()
        self.detail_stack.addWidget(self._build_station_view())

        # 对话式日志流
        self.scroll = FScrollArea()
        self.scroll.setWidgetResizable(True)
        # 同 _page_scroll：无选择器样式表会级联子控件，禁止在这里写；
        # 透明走全局 QSS 的 QScrollArea 规则。
        holder = QWidget()
        self._msg_holder = holder
        self.msg_layout = QVBoxLayout(holder)
        self.msg_layout.setContentsMargins(0, 4, 0, 4)
        self.msg_layout.setSpacing(12)
        self.msg_layout.addStretch(1)
        self.scroll.setWidget(holder)
        self.detail_stack.addWidget(self.scroll)
        self.detail_stack.setCurrentIndex(0)
        lay.addWidget(self.detail_stack, 1)
        # 心跳秒级刷新；运行中顺带刷新工位事件流（只读文件，开销小）
        self._station_timer = QTimer(self)
        self._station_timer.setInterval(1000)
        self._station_timer.timeout.connect(self._tick_station)
        self._station_timer.start()

        # 底部圆角输入框（仿 Codex composer）
        composer = make_card("composer")
        composer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        clay = QVBoxLayout(composer)
        clay.setContentsMargins(12, 8, 12, 12)
        clay.setSpacing(8)
        quick_row = QHBoxLayout()
        quick_row.setSpacing(SP_SM)
        self.quick_edit = FLineEdit()
        self.quick_edit.setPlaceholderText("一句话说清目标，例如：把报告转成 PDF 并按章节排序")
        self.quick_edit.returnPressed.connect(self.on_quick_create)
        quick_row.addWidget(self.quick_edit, 1)
        self.quick_btn = FPrimaryButton("开始")
        self.quick_btn.setObjectName("runBtn")
        self.quick_btn.clicked.connect(self.on_quick_create)
        quick_row.addWidget(self.quick_btn)
        self.advanced_btn = FButton("高级配置 ▾")
        self.advanced_btn.setCheckable(True)
        self.advanced_btn.toggled.connect(self._toggle_advanced)
        quick_row.addWidget(self.advanced_btn)
        clay.addLayout(quick_row)
        self.advanced_box = QWidget()
        adv_lay = QVBoxLayout(self.advanced_box)
        adv_lay.setContentsMargins(0, 0, 0, 0)
        adv_lay.setSpacing(SP_SM)
        clay.addWidget(self.advanced_box)
        self.title_edit = FLineEdit()
        self.title_edit.setPlaceholderText("给这个任务起个名字")
        adv_lay.addWidget(self.title_edit)
        self.brief_edit = FTextEdit()
        self.brief_edit.setPlaceholderText("要做什么、产出什么、哪些不能碰。范围写清，监工就按这个范围派活。")
        self.brief_edit.setFixedHeight(84)
        self.accept_edit = FTextEdit()
        self.accept_edit.setPlaceholderText("一条一行，写能直接检查的标准。监工逐条验，不合格打回重干。")
        self.accept_edit.setFixedHeight(84)
        if FLUENT:
            # Fluent 分段页签 + 堆叠页，切换带淡入
            self.tabs = QStackedWidget()
            self.tabs.addWidget(self.brief_edit)
            self.tabs.addWidget(self.accept_edit)
            seg = style_segmented(SegmentedWidget())
            seg.addItem("brief", "派活单",
                        lambda: self._composer_tab(0))
            seg.addItem("accept", "验收单",
                        lambda: self._composer_tab(1))
            seg.setCurrentItem("brief")
            clay.addWidget(seg)
            clay.addWidget(self.tabs)
        else:
            self.tabs = QTabWidget()
            self.tabs.addTab(self.brief_edit, "派活单")
            self.tabs.addTab(self.accept_edit, "验收单")
            self.tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        # QStackedWidget/QTabWidget 的 sizeHint 会把编辑区撑高；锁定实际高度，
        # 多余空间留给消息流，composer 只包住自己的内容。
        self.tabs.setFixedHeight(84 if FLUENT else 116)
        adv_lay.addWidget(self.tabs)
        btn_row = QHBoxLayout()
        self.hint_label = QLabel()
        hint = self.hint_label
        hint.setObjectName("dim")
        btn_row.addWidget(hint)
        btn_row.addStretch(1)
        self.run_btn = FPrimaryButton("派活运行")
        self.run_btn.setObjectName("runBtn")
        self.run_btn.clicked.connect(self.on_run_composer)
        btn_row.addWidget(self.run_btn)
        adv_lay.addLayout(btn_row)
        self.advanced_box.setVisible(False)
        lay.addWidget(composer)
        # 底部状态栏：额度小条 + 心跳 + 版本
        status_bar = QHBoxLayout()
        status_bar.setSpacing(SP_MD)
        self.status_quota_label = QLabel("额度 —")
        self.status_quota_label.setObjectName("dim")
        status_bar.addWidget(self.status_quota_label)
        self.status_heartbeat_label = QLabel("心跳 —")
        self.status_heartbeat_label.setObjectName("dim")
        status_bar.addWidget(self.status_heartbeat_label)
        status_bar.addStretch(1)
        ver = QLabel("v2.6")
        ver.setObjectName("dim")
        status_bar.addWidget(ver)
        lay.addLayout(status_bar)
        return main

    # ---------- 四工位视图 ----------
    def _build_approval_banner(self):
        frame = QFrame()
        frame.setObjectName("approvalBanner")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(SP_LG, SP_LG, SP_LG, SP_LG)
        lay.setSpacing(SP_MD)
        self.approval_label = QLabel()
        self.approval_label.setWordWrap(True)
        self.approval_label.setStyleSheet(
            f"color: {AMBER_TEXT}; font-size: {scaled_font_px(13)}px; font-weight: bold;"
            " background: transparent;")
        lay.addWidget(self.approval_label, 1)
        self.approve_btn = FButton("批准并运行")
        self.approve_btn.setObjectName("secondaryActionBtn")
        self.approve_btn.clicked.connect(self._approve_current)
        lay.addWidget(self.approve_btn)
        self.reject_btn = FButton("拒绝")
        self.reject_btn.setObjectName("dangerBtn")
        self.reject_btn.clicked.connect(self._reject_current)
        lay.addWidget(self.reject_btn)
        frame.setVisible(False)
        self.approval_banner = frame
        return frame

    def _build_blocked_banner(self):
        frame = QFrame()
        frame.setObjectName("blockedBanner")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(SP_LG, SP_MD, SP_LG, SP_MD)
        self.blocked_label = QLabel()
        self.blocked_label.setWordWrap(True)
        self.blocked_label.setStyleSheet(
            f"color: {RED_TEXT}; font-size: {scaled_font_px(13)}px; font-weight: bold;"
            " background: transparent;")
        lay.addWidget(self.blocked_label, 1)
        frame.setVisible(False)
        self.blocked_banner = frame
        return frame

    def _build_station_view(self):
        scroll = FScrollArea()
        scroll.setWidgetResizable(True)
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 8, 0, 8)
        lay.setSpacing(16)
        grid = QGridLayout()
        grid.setSpacing(16)
        self._station_widgets = {}
        for i, (role, label, color) in enumerate(STATIONS):
            card = QFrame(); card.setObjectName("stationCard")
            clay = QVBoxLayout(card)
            clay.setContentsMargins(SP_LG, SP_LG, SP_LG, SP_LG)
            clay.setSpacing(SP_MD)
            # 内缩圆角身份色条：不压外框 16px 圆角，四卡一眼可分
            accent_bar = QFrame()
            accent_bar.setFixedSize(36, 3)
            accent_bar.setStyleSheet(
                f"background: {color}; border: none; border-radius: 999px;")
            clay.addWidget(accent_bar, 0, Qt.AlignLeft)
            head = QHBoxLayout()
            head.setSpacing(8)
            head.addWidget(dot_label(color))
            title = QLabel(label)
            title.setFont(mono_font(14, bold=True))
            title.setStyleSheet(f"color: {color}; background: transparent;")
            head.addWidget(title)
            emp = QLabel("—")
            emp.setObjectName("dim")
            emp.setFont(body_font(12))
            head.addWidget(emp, 1)
            state = QLabel("—")
            state.setFont(mono_font(11, bold=True))
            state.setStyleSheet(_pill_stylesheet("—"))
            state.setAlignment(Qt.AlignCenter)
            head.addWidget(state)
            clay.addLayout(head)
            summary = QFrame()
            summary.setObjectName("stationSummary")
            slay = QVBoxLayout(summary)
            slay.setContentsMargins(SP_MD, SP_MD, SP_MD, SP_MD)
            events = QLabel("暂无事件")
            events.setWordWrap(True)
            events.setFont(mono_font(12))
            events.setStyleSheet(f"color: {TEXT_DIM}; background: transparent;")
            events.setTextInteractionFlags(Qt.TextSelectableByMouse)
            events.setMinimumHeight(96)
            events.setAlignment(Qt.AlignTop | Qt.AlignLeft)
            slay.addWidget(events)
            clay.addWidget(summary, 1)
            concl = QLabel("最近结论 —")
            concl.setWordWrap(True)
            concl.setStyleSheet(
                f"color: {TEXT}; font-size: {scaled_font_px(13)}px; font-weight: bold;"
                " background: transparent;")
            clay.addWidget(concl)
            self._station_widgets[role] = {
                "employee": emp, "state": state, "events": events, "conclusion": concl}
            grid.addWidget(card, i // 2, i % 2)
        lay.addLayout(grid)
        # 留言卡
        inbox = QFrame(); inbox.setObjectName("inboxCard")
        ilay = QVBoxLayout(inbox)
        ilay.setContentsMargins(SP_LG, SP_LG, SP_LG, SP_LG)
        ilay.setSpacing(SP_MD)
        ititle = QLabel("给监工留言（下一轮 attempt 消费）")
        ititle.setFont(mono_font(13, bold=True))
        ititle.setStyleSheet(f"color: {AMBER_TEXT}; background: transparent;")
        ilay.addWidget(ititle)
        self.inbox_list_label = QLabel("暂无留言")
        self.inbox_list_label.setWordWrap(True)
        self.inbox_list_label.setStyleSheet(
            f"color: {TEXT_DIM}; font-size: {scaled_font_px(12)}px; background: transparent;")
        ilay.addWidget(self.inbox_list_label)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.inbox_edit = FLineEdit()
        self.inbox_edit.setPlaceholderText("留言内容，发送后下一轮监工 prompt 自动带入")
        self.inbox_edit.returnPressed.connect(self._send_inbox_message)
        row.addWidget(self.inbox_edit, 1)
        self.inbox_send_btn = FButton("发送留言")
        self.inbox_send_btn.setObjectName("sendBtn")
        self.inbox_send_btn.clicked.connect(self._send_inbox_message)
        row.addWidget(self.inbox_send_btn)
        ilay.addLayout(row)
        lay.addWidget(inbox)
        lay.addStretch(1)
        scroll.setWidget(holder)
        self.station_scroll = scroll
        return scroll

    def _set_detail_view(self, index):
        self.detail_stack.setCurrentIndex(index)
        for i, btn in enumerate(self._view_btns):
            btn.setChecked(i == index)
        if index == 0:
            self.refresh_station_view()
        else:
            self._scroll_messages_to_bottom()

    def _employee_display(self, role, status):
        key = {"supervisor": "supervisorEmployeeId", "executor": "executorEmployeeId",
               "reviewer": "reviewerEmployeeId"}.get(role)
        emp_id = (status or {}).get(key) if key else None
        if not emp_id:
            emp_id = ((self.cfg.get("roles") or {}).get(role) or {}).get("employeeId")
        if not emp_id:
            return "未配置"
        emp = engine.get_employee(self.cfg, emp_id) or {}
        return ROLE_SHORT.get(emp_id) or emp.get("name") or emp_id

    def _station_state(self, role, status, evs):
        raw_st = (status or {}).get("status")
        st = engine.normalize_status(raw_st) if raw_st else ""
        types = [str(e.get("type") or "") for e in evs]
        if role == "planner":
            return {"waiting_approval": "待审批", "blocked": "已阻塞",
                    "rejected": "已拒绝"}.get(st, "已规划" if evs else "—")
        if role == "supervisor":
            return {"running": "运行中", "completed": "已完成", "failed": "已失败",
                    "reviewing": "复核中", "paused": "已暂停",
                    "blocked": "已阻塞", "waiting_approval": "待审批"}.get(st, STATUS_LABELS.get(st, "—"))
        if role == "executor":
            if "executor_reported" in types:
                return "已汇报"
            if "executor_dispatched" in types:
                return "执行中" if st in ("running", "reviewing") else "已派发"
            return "—"
        verdict = (status or {}).get("lastReviewVerdict")
        rounds = (status or {}).get("reviewRounds") or 0
        if verdict:
            return f"{verdict}" + (f" · 返工 {rounds} 轮" if rounds else "")
        return "审查中" if "review_started" in types else "—"

    def refresh_station_view(self, status=None):
        if not hasattr(self, "_station_widgets"):
            return
        task_id = self.current_task_id
        if not task_id:
            for w in self._station_widgets.values():
                w["employee"].setText("—"); w["state"].setText("—")
                w["state"].setStyleSheet(_pill_stylesheet("—"))
                w["events"].setText("暂无事件 · 选中任务后显示工位动态"); w["conclusion"].setText("最近结论 —")
            self.inbox_list_label.setText("选中任务后可留言")
            self.inbox_edit.setEnabled(False); self.inbox_send_btn.setEnabled(False)
            self.approval_banner.setVisible(False); self.blocked_banner.setVisible(False)
            self.heartbeat_label.setText("最后心跳 —")
            return
        try:
            d = engine.task_dir(self.cfg, task_id)
        except Exception:
            return
        if status is None:
            try:
                status = engine.normalize_status_dict(
                    json.loads((d / "status.json").read_text(encoding="utf-8")))
            except Exception:
                status = {}
        try:
            events = engine.read_events(d, limit=None)
        except TypeError:
            events = engine.read_events(d)
        except Exception:
            events = []
        grouped = {role: [] for role, _l, _c in STATIONS}
        for ev in events or []:
            if isinstance(ev, dict):
                grouped[_station_for_event(ev)].append(ev)
        for role, _label, _color in STATIONS:
            w = self._station_widgets[role]
            evs = grouped[role]
            w["employee"].setText(self._employee_display(role, status))
            state_text = self._station_state(role, status, evs)
            w["state"].setText(state_text)
            w["state"].setStyleSheet(_pill_stylesheet(state_text))
            lines = []
            for ev in evs[-8:]:
                ts = str(ev.get("timestamp") or "")[11:19]
                summ = _event_summary(ev)
                lines.append(
                    f'<span style="color:{GRAY}">{ts}</span> '
                    f'<span style="color:{TEXT}">{ev.get("type")}</span>'
                    + (f' <span style="color:{TEXT_DIM}">{summ}</span>' if summ else ""))
            empty_hint = {
                "planner": "暂无事件 · 派活单与审批记录会出现在这里",
                "supervisor": "暂无事件 · 任务运行后显示派发与判定",
                "executor": "暂无事件 · 执行者派发/汇报会出现在这里",
                "reviewer": "暂无事件 · 监工 PASS 后显示审查结论",
            }[role]
            w["events"].setText(
                '<p style="line-height:150%">' + "<br/>".join(lines) + "</p>"
                if lines else empty_hint)
            if evs:
                last = evs[-1]
                summ = _event_summary(last)
                w["conclusion"].setText(
                    f"最近结论 {last.get('type')}" + (f" · {summ}" if summ else ""))
            else:
                w["conclusion"].setText("最近结论 —")
        # 审查结论优先显示 verdict
        if status.get("lastReviewVerdict"):
            self._station_widgets["reviewer"]["conclusion"].setText(
                f"最近结论 {status['lastReviewVerdict']}"
                f" · 返工 {status.get('reviewRounds') or 0} 轮")
        self.heartbeat_label.setText(_heartbeat_text(status))
        self._refresh_inbox_list(d)
        self._update_banners(status, d)

    def _refresh_inbox_list(self, d):
        self.inbox_edit.setEnabled(True); self.inbox_send_btn.setEnabled(True)
        msgs = []
        try:
            msgs = engine.list_inbox_messages(d) or []
        except Exception:
            msgs = []
        if not msgs:
            self.inbox_list_label.setText("暂无留言 · 在下方输入，下一轮监工自动收到")
            return
        lines = []
        for m in msgs[-10:]:
            if not isinstance(m, dict):
                continue
            mark = "待消费" if m.get("status") == "pending" else "已消费"
            lines.append(f"[{mark}] {m.get('text') or ''}")
        self.inbox_list_label.setText("\n".join(lines) or "暂无留言")

    def _update_banners(self, status, d):
        st = engine.normalize_status((status or {}).get("status"))
        if st == "waiting_approval":
            hits = []
            try:
                approval = json.loads((d / "approval.json").read_text(encoding="utf-8"))
                hits = approval.get("riskHits") or []
            except Exception:
                hits = []
            parts = []
            for h in hits:
                if isinstance(h, dict):
                    parts.append(str(h.get("rule") or "") +
                                 (f"：{h.get('excerpt')}" if h.get("excerpt") else ""))
                else:
                    parts.append(str(h))
            self.approval_label.setText(
                "高风险任务待审批" + ("\n" + "\n".join(parts) if parts else ""))
            self.approval_banner.setVisible(True)
        else:
            self.approval_banner.setVisible(False)
        if st == "blocked":
            cause = (status.get("blockCause") or status.get("blockReason")
                     or status.get("lastReviewVerdict") or "未知原因")
            self.blocked_label.setText(
                f"任务已阻塞：{cause} · 审查返工 {status.get('reviewRounds') or 0} 轮，等待老板仲裁")
            self.blocked_banner.setVisible(True)
        else:
            self.blocked_banner.setVisible(False)

    def _send_inbox_message(self):
        text = self.inbox_edit.text().strip()
        if not text or not self.current_task_id:
            return
        try:
            engine.add_inbox_message(
                engine.task_dir(self.cfg, self.current_task_id), "supervisor", text)
        except Exception as err:
            QMessageBox.warning(self, "留言失败", str(err))
            return
        self.inbox_edit.clear()
        self.refresh_station_view()

    def _approve_current(self):
        if not self.current_task_id or self._running:
            return
        try:
            engine.approve_task(engine.task_dir(self.cfg, self.current_task_id))
        except Exception as err:
            QMessageBox.warning(self, "批准失败", str(err))
            return
        self.append_message("系统", "已批准高风险任务，开始运行。")
        self.refresh_station_view()
        self._run_task(self.current_task_id)

    def _reject_current(self):
        if not self.current_task_id or self._running:
            return
        try:
            engine.reject_task(engine.task_dir(self.cfg, self.current_task_id))
        except Exception as err:
            QMessageBox.warning(self, "拒绝失败", str(err))
            return
        self.append_message("系统", "已拒绝该高风险任务。")
        self.refresh_tasks(select_id=self.current_task_id)
        self.refresh_station_view()

    def _tick_station(self):
        if not self.current_task_id or not hasattr(self, "detail_stack"):
            return
        if self._running:
            self.refresh_station_view()
            return
        # 空闲时只更新心跳秒数，避免每秒重读事件流/留言造成闪烁
        try:
            d = engine.task_dir(self.cfg, self.current_task_id)
            status = engine.normalize_status_dict(
                json.loads((d / "status.json").read_text(encoding="utf-8")))
            self.heartbeat_label.setText(_heartbeat_text(status))
            if hasattr(self, "status_heartbeat_label"):
                self.status_heartbeat_label.setText(_heartbeat_text(status))
        except Exception:
            pass

    def _composer_tab(self, index):
        self.tabs.setCurrentIndex(index)
        fade_in(self.tabs.currentWidget(), duration=160, start=0.4)

    # ---------- 消息流 ----------
    _MAX_MSG_BLOCKS = 200
    _MAX_MERGED_LINES = 40

    def clear_messages(self):
        self._pending_logs.clear()
        self._log_flush_timer.stop()
        self._msg_last_role = None
        self._msg_last_body = None
        self._msg_last_lines = 0
        holder = getattr(self, "_msg_holder", None)
        toggle_updates = holder is not None and not self._bulk_messages
        if toggle_updates:
            holder.setUpdatesEnabled(False)
        try:
            while self.msg_layout.count() > 1:
                item = self.msg_layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
        finally:
            if toggle_updates:
                holder.setUpdatesEnabled(True)

    def _trim_messages(self):
        """限制消息气泡总数，防止长任务无限累积 Widget 拖慢布局。"""
        excess = (self.msg_layout.count() - 1) - self._MAX_MSG_BLOCKS
        while excess > 0:
            item = self.msg_layout.takeAt(0)
            if item and item.widget():
                item.widget().deleteLater()
            excess -= 1

    def _scroll_messages_to_bottom(self):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def append_message(self, role, text, merge=False):
        text = (text or "").rstrip()
        if not text:
            return
        if (merge and self._msg_last_role == role
                and self._msg_last_body is not None
                and self._msg_last_lines < self._MAX_MERGED_LINES):
            new_lines = text.count("\n") + 1
            if self._msg_last_lines + new_lines <= self._MAX_MERGED_LINES:
                self._msg_last_body.setText(self._msg_last_body.text() + "\n" + text)
                self._msg_last_lines += new_lines
                if not self._bulk_messages:
                    self._scroll_messages_to_bottom()
                return
        frame = QFrame()
        frame.setObjectName("msg")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        head_row = QHBoxLayout()
        head_row.setSpacing(SP_SM)
        head_row.addWidget(dot_label(ROLE_COLORS.get(role, TEXT_DIM)))
        head = QLabel(role)
        head.setObjectName("roleName")
        head.setFont(mono_font(11, bold=True, letter_spacing=0.6))
        head_row.addWidget(head)
        head_row.addStretch(1)
        body = QLabel(text)
        body.setStyleSheet(f"color: {TEXT}; font-size: {scaled_font_px(13)}px; background: transparent;")
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addLayout(head_row)
        lay.addWidget(body)
        self.msg_layout.insertWidget(self.msg_layout.count() - 1, frame)
        self._msg_last_role = role if merge else None
        self._msg_last_body = body if merge else None
        self._msg_last_lines = (text.count("\n") + 1) if merge else 0
        self._trim_messages()
        if not self._bulk_messages and not merge:
            fade_in(frame, duration=180)
        if not self._bulk_messages:
            self._scroll_messages_to_bottom()

    @staticmethod
    def _classify_log_line(line):
        if (line.startswith("---") or line.startswith("[")
                or line.startswith("结果:") or line.startswith("自动换人")):
            return "系统"
        return "监工"

    def append_log_line(self, line):
        line = line.rstrip("\n")
        if not line.strip():
            return
        if self._bulk_messages:
            self.append_message(self._classify_log_line(line), line, merge=True)
            return
        # 实时日志流走 50ms 批处理，避免高频子进程输出轰炸主线程。
        self._pending_logs.append(line)
        if not self._log_flush_timer.isActive():
            self._log_flush_timer.start()

    def _flush_pending_logs(self):
        if not self._pending_logs:
            return
        batch = self._pending_logs
        self._pending_logs = []
        # 合并相邻同角色行，一次批量写入 UI
        grouped = []
        for line in batch:
            role = self._classify_log_line(line)
            if grouped and grouped[-1][0] == role and len(grouped[-1][1]) < self._MAX_MERGED_LINES:
                grouped[-1][1].append(line)
            else:
                grouped.append((role, [line]))
        holder = getattr(self, "_msg_holder", None)
        if holder is not None:
            holder.setUpdatesEnabled(False)
        self._bulk_messages += 1
        try:
            for role, lines in grouped:
                self.append_message(role, "\n".join(lines), merge=True)
        finally:
            self._bulk_messages -= 1
            if holder is not None:
                holder.setUpdatesEnabled(True)
        self._scroll_messages_to_bottom()

    # ---------- 工位 / 换人 ----------
    def _fill_combo(self, combo, role):
        combo.clear()
        current = (self.cfg["roles"].get(role) or {}).get("employeeId")
        for emp in self.cfg["employees"]:
            if emp.get("type") == "manual":
                continue
            label = emp["name"] + ("" if emp.get("enabled") is not False else "（未启用）")
            combo.addItem(label, emp["id"])
            if emp["id"] == current:
                combo.setCurrentIndex(combo.count() - 1)

    def refresh_role_combos(self):
        self.refresh_health_dots()
        self._refreshing = True
        try:
            self._fill_combo(self.sup_combo, "supervisor")
            self._fill_combo(self.exec_combo, "executor")
        finally:
            self._refreshing = False

    def on_swap(self, role, combo):
        if self._refreshing or self._running:
            return
        employee_id = combo.currentData()
        current = (self.cfg["roles"].get(role) or {}).get("employeeId")
        if not employee_id or employee_id == current:
            return
        result = engine.swap_role(self.cfg, role, employee_id)
        engine.save_config(self.cfg)
        label = self.cfg["roles"][role].get("label", role)
        self.append_message(
            "系统",
            f"已一键换人：{label} {result['from']} -> {result['to']}"
            f"（旧员工进替补队列头部：{' -> '.join(result['fallback']) or '无'}）")

    # ---------- 健康 ----------
    def refresh_health_dots(self):
        """渲染侧栏三工位流水线：规划 → 监工 → 执行，员工名 + 健康点。"""
        while self.pipeline_box.count():
            item = self.pipeline_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    sub = item.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        self._pipeline_dots = []
        employees = {e["id"]: e for e in self.cfg["employees"]}
        stations = [("planner", "规划"), ("supervisor", "监工"), ("executor", "执行")]
        for idx, (role, label) in enumerate(stations):
            emp_id = (self.cfg["roles"].get(role) or {}).get("employeeId") or ""
            emp = employees.get(emp_id) or {}
            ok = self.health_cache.get(emp_id, (None, ""))[0]
            color = GREEN if ok else (RED if ok is False else GRAY)
            row = QHBoxLayout()
            row.setSpacing(8)
            dot = dot_label(color)
            dot.setProperty("dotColor", color)
            self._pipeline_dots.append(dot)
            row.addWidget(dot)
            role_lab = QLabel(label)
            role_lab.setObjectName("roleChip")
            role_lab.setAlignment(Qt.AlignCenter)
            role_lab.setFont(mono_font(11, bold=True))
            role_lab.setSizePolicy(QSizePolicy.Preferred,
                                   QSizePolicy.Preferred)
            # QSS: padding 2px 8px + 1px 边框；最小宽 = 实际字宽
            # + 左右 padding/边框（随字号缩放），避免字边被挤掉。
            role_lab.setMinimumWidth(
                role_lab.fontMetrics().horizontalAdvance(label)
                + scaled_font_px(18))
            row.addWidget(role_lab)
            name = QLabel(ROLE_SHORT.get(emp_id, emp.get("name") or emp_id or "未配置"))
            name.setStyleSheet(f"color: {TEXT}; font-size: {scaled_font_px(12)}px; background: transparent;")
            tip = emp.get("name") or emp_id
            if emp.get("expiryDate"):
                tip += f" · 会员到期 {emp['expiryDate']}"
            detail = self.health_cache.get(emp_id, (None, ""))[1]
            if detail:
                tip += f"\n{detail}"
            name.setToolTip(tip)
            row.addWidget(name, 1)
            health_text = "正常" if ok else ("异常" if ok is False else "未检查")
            health_color = (GREEN_TEXT if ok else
                            (RED_TEXT if ok is False else TEXT_DIM))
            health_lab = QLabel(health_text)
            health_lab.setStyleSheet(
                f"color: {health_color}; font-family: {FONT_MONO}; "
                f"font-size: {scaled_font_px(11)}px; background: transparent;")
            row.addWidget(health_lab)
            self.pipeline_box.addLayout(row)
            if idx < len(stations) - 1:
                link = QLabel("│")
                link.setStyleSheet(f"color: {BORDER_STRONG}; font-size: {scaled_font_px(10)}px; background: transparent;")
                link.setSizePolicy(QSizePolicy.Preferred,
                                   QSizePolicy.Preferred)
                link.setMinimumWidth(scaled_font_px(14))
                link.setAlignment(Qt.AlignCenter)
                self.pipeline_box.addWidget(link)

    def _set_pulse_active(self, active):
        if active:
            self._pulse_on = False
            if not self._pulse_timer.isActive():
                self._pulse_timer.start()
        else:
            if self._pulse_timer.isActive():
                self._pulse_timer.stop()
            self._pulse_on = False
            self._apply_dot_pulse(dim=False)

    def _apply_dot_pulse(self, dim):
        alpha = "55" if dim else ""
        for dot in self._pipeline_dots:
            color = dot.property("dotColor") or GRAY
            dot.setStyleSheet(
                f"color: {color}{alpha}; font-size: {scaled_font_px(10)}px; background: transparent;")

    def _pulse_dots(self):
        """任务运行中健康点呼吸脉冲；停跑恢复常亮。"""
        if not self._running:
            self._set_pulse_active(False)
            return
        self._pulse_on = not self._pulse_on
        self._apply_dot_pulse(dim=self._pulse_on)

    def refresh_health(self):
        if self._thread is not None:
            return
        cfg = self.cfg
        self._start_worker(
            lambda _log: engine.health_all(cfg),
            on_done=self._health_done, on_fail=lambda e: self.append_message("系统", f"健康检查失败: {e}"))

    def _health_done(self, results):
        for r in results:
            self.health_cache[r["id"]] = (r["ok"], r["detail"])
        self.refresh_health_dots()
        if hasattr(self, "quota_panel"):
            self.quota_panel.refresh_workbuddy()

    # ---------- 任务 ----------
    @staticmethod
    def _single_dir_signature(dir_path, name):
        entry = [name]
        for fname in ("status.json", "log.txt"):
            try:
                st = os.stat(os.path.join(dir_path, fname))
                entry.append((st.st_mtime_ns, st.st_size))
            except OSError:
                entry.append(None)
        return tuple(entry)

    def _single_task_signature(self, task_id):
        try:
            d = engine.task_dir(self.cfg, task_id)
            if not d.is_dir():
                return None
            return self._single_dir_signature(str(d), task_id)
        except (OSError, ValueError):
            return None

    def _tasks_signature(self):
        """tasks 目录签名：每个任务的 status/log 修改时间与大小。

        外部进程新建任务、改状态、写日志都会改变签名；签名不变时
        轮询直接返回，不重建列表、不闪烁。
        """
        try:
            root = engine.tasks_root(self.cfg)
            if not root.exists():
                return ()
            sig = []
            with os.scandir(root) as it:
                dirs = [e for e in it if e.is_dir(follow_symlinks=False)]
            dirs.sort(key=lambda e: e.name)
            for child in dirs:
                sig.append(self._single_dir_signature(child.path, child.name))
            return tuple(sig)
        except OSError:
            return None

    def _poll_external_tasks(self):
        """同步外部创建/运行的任务到侧栏与当前查看的任务。

        保留选中项、列表滚动位置、composer 输入与焦点；
        本地正在运行的任务走 on_log 实时流，不重复刷新消息。
        """
        if not hasattr(self, "task_list"):
            return
        sig = self._tasks_signature()
        if sig is None or sig == self._tasks_sig:
            return
        current_item = self.task_list.currentItem()
        selected_id = (current_item.data(Qt.UserRole)
                       if current_item is not None else self.current_task_id)
        list_bar = self.task_list.verticalScrollBar()
        list_scroll = list_bar.value()
        focus_widget = QApplication.focusWidget()
        # refresh_tasks 会更新 _tasks_sig；先记下当前任务是否被外部改动。
        viewed_changed = (
            self.current_task_id is not None and not self._running
            and self._task_signature(sig, self.current_task_id)
            != self._viewed_task_sig)
        self.refresh_tasks(select_id=selected_id, known_sig=sig)
        list_bar.setValue(list_scroll)
        if viewed_changed and self._task_signature(sig, self.current_task_id) is None:
            # 当前任务被外部删除：只提示一次，不反复刷错误、不动 composer。
            self._viewed_task_sig = None
            self.append_message("系统", "当前任务已被外部删除。")
        elif viewed_changed:
            bar = self.scroll.verticalScrollBar()
            at_bottom = bar.value() >= bar.maximum() - 4
            msg_scroll = bar.value()
            self.show_task(self.current_task_id)
            if at_bottom:
                bar.setValue(bar.maximum())
            else:
                bar.setValue(msg_scroll)
        if focus_widget is not None and focus_widget is not QApplication.focusWidget():
            focus_widget.setFocus()

    @staticmethod
    def _task_signature(sig, task_id):
        for entry in sig or ():
            if entry and entry[0] == task_id:
                return entry
        return None

    def refresh_tasks(self, select_id=None, known_sig=None):
        self._refreshing = True
        self.task_list.blockSignals(True)
        self.task_list.setUpdatesEnabled(False)
        try:
            self.task_list.clear()
            tasks = [t for t in engine.list_tasks(self.cfg)
                     if not t.get("archived")]
            needs = [t for t in tasks if engine.normalize_status(
                t.get("status")) in NEEDS_YOU_STATES]
            self._needs_you_ids = [t["id"] for t in needs]
            if hasattr(self, "attention_btn"):
                self.attention_btn.setText(
                    f"{len(tasks)} 个任务 · {len(needs)} 个需要你")
                color = AMBER_TEXT if needs else TEXT_DIM
                self.attention_btn.setStyleSheet(
                    f"color: {color}; font-weight: bold; background: transparent;")
            grouped = {name: [] for name, _ in TASK_GROUPS}
            for t in tasks:
                st = engine.normalize_status(t.get("status"))
                for name, states in TASK_GROUPS:
                    if st in states:
                        grouped[name].append(t)
                        break
                else:
                    grouped["历史任务"].append(t)
            for name, _states in TASK_GROUPS:
                rows = grouped[name]
                if not rows:
                    continue
                head = QListWidgetItem()
                head.setFlags(Qt.NoItemFlags)
                lab = QLabel(name)
                lab.setObjectName("sidebarSection")
                lab.setStyleSheet(
                    f"color: {TEXT_DIM}; font-size: {scaled_font_px(11)}px;"
                    " font-weight: bold; background: transparent;")
                head.setSizeHint(lab.sizeHint())
                self.task_list.addItem(head)
                self.task_list.setItemWidget(head, lab)
                for status in rows:
                    st = engine.normalize_status(status.get("status"))
                    item = QListWidgetItem()
                    item.setData(Qt.UserRole, status["id"])
                    item.setData(Qt.UserRole + 1, status)
                    row = QWidget()
                    row.setObjectName("taskRow")
                    tint = {"waiting_approval": AMBER_TEXT, "blocked": AMBER_TEXT,
                            "completed": GREEN_TEXT, "failed": RED_TEXT}.get(st)
                    bg = "transparent"
                    row.setStyleSheet(f"#taskRow {{ background: {bg}; }}")
                    outer = QHBoxLayout(row)
                    outer.setContentsMargins(SP_XS, SP_XS, SP_XS, SP_XS)
                    outer.setSpacing(SP_SM)
                    glyph = QLabel(STATUS_GLYPHS.get(st, "●"))
                    glyph.setStyleSheet(
                        f"color: {_glyph_color(st)}; font-size: {scaled_font_px(13)}px;"
                        " font-weight: bold; background: transparent;")
                    glyph.setAlignment(Qt.AlignCenter)
                    glyph.setMinimumWidth(scaled_font_px(16))
                    outer.addWidget(glyph)
                    col = QVBoxLayout()
                    col.setSpacing(0)
                    line1 = QHBoxLayout()
                    prefix = "★ " if status.get("pinned") else ""
                    title = QLabel(prefix + (status.get("title") or status["id"]))
                    title_color = tint or TEXT
                    title.setStyleSheet(
                        f"color: {title_color}; font-size: {scaled_font_px(13)}px;"
                        " background: transparent;")
                    line1.addWidget(title, 1)
                    state = QLabel(STATUS_LABELS.get(st, st))
                    state.setStyleSheet(
                        f"color: {_glyph_color(st)}; font-size: {scaled_font_px(11)}px;"
                        " font-weight: bold; background: transparent;")
                    line1.addWidget(state)
                    col.addLayout(line1)
                    meta = _task_meta_text(status, st)
                    if meta:
                        mlab = QLabel(meta)
                        mlab.setStyleSheet(
                            f"color: {TEXT_DIM}; font-size: {scaled_font_px(11)}px;"
                            " background: transparent;")
                        col.addWidget(mlab)
                    outer.addLayout(col, 1)
                    item.setSizeHint(row.sizeHint())
                    self.task_list.addItem(item)
                    self.task_list.setItemWidget(item, row)
                    if status["id"] == select_id:
                        self.task_list.setCurrentItem(item)
        finally:
            self.task_list.setUpdatesEnabled(True)
            self.task_list.blockSignals(False)
            self._refreshing = False
            self._tasks_sig = known_sig if known_sig is not None else self._tasks_signature()

    def _jump_needs_you(self):
        ids = getattr(self, "_needs_you_ids", [])
        if not ids:
            return
        for i in range(self.task_list.count()):
            if self.task_list.item(i).data(Qt.UserRole) == ids[0]:
                self.task_list.setCurrentItem(self.task_list.item(i))
                break
        if not self._running:
            self.show_task(ids[0])

    def _remove_task_item(self, task_id):
        self.task_list.blockSignals(True)
        try:
            for i in range(self.task_list.count()):
                if self.task_list.item(i).data(Qt.UserRole) == task_id:
                    self.task_list.takeItem(i)
                    break
        finally:
            self.task_list.blockSignals(False)

    def on_task_selected(self, current, _previous):
        if self._refreshing or current is None or self._running:
            return
        self.show_task(current.data(Qt.UserRole))

    def on_task_context_menu(self, pos):
        item = self.task_list.itemAt(pos)
        if item is None:
            return
        self.task_list.setCurrentItem(item)
        status = item.data(Qt.UserRole + 1) or {}
        task_id = item.data(Qt.UserRole)
        menu = FMenu(self)
        # RoundMenu.exec_ 不返回所选动作，必须走 triggered 信号
        act_pin = menu.addAction("取消置顶" if status.get("pinned") else "置顶")
        act_rename = menu.addAction("重命名")
        act_archive = menu.addAction("取消归档" if status.get("archived") else "归档")
        menu.addSeparator()
        act_delete = menu.addAction("删除")
        act_pin.triggered.connect(lambda: self._ctx_pin(task_id, status))
        act_rename.triggered.connect(lambda: self._ctx_rename(task_id, status))
        act_archive.triggered.connect(lambda: self._ctx_archive(task_id, status))
        act_delete.triggered.connect(lambda: self._ctx_delete(task_id, status))
        menu.exec_(self.task_list.viewport().mapToGlobal(pos))

    def _ctx_pin(self, task_id, status):
        engine.update_task_meta(self.cfg, task_id, pinned=not status.get("pinned"))
        self.refresh_tasks(select_id=task_id)

    def _ctx_archive(self, task_id, status):
        engine.update_task_meta(self.cfg, task_id, archived=not status.get("archived"))
        self._remove_task_item(task_id)
        if self.current_task_id == task_id:
            self.on_new_task()
        self._tasks_sig = self._tasks_signature()

    def _ctx_rename(self, task_id, status):
        name, ok = QInputDialog.getText(
            self, "重命名任务", "新名称：", text=status.get("title") or "")
        if ok and name.strip():
            engine.update_task_meta(self.cfg, task_id, title=name.strip())
            if self.current_task_id == task_id:
                self.task_title.setText(name.strip())
            self.refresh_tasks(select_id=task_id)

    def _ctx_delete(self, task_id, status):
        if self._running and self.current_task_id == task_id:
            QMessageBox.warning(self, "正在运行", "这个任务正在运行，先等它跑完再删。")
            return
        ret = QMessageBox.question(
            self, "删除任务",
            f"确定删除「{status.get('title') or task_id}」吗？\n任务文件夹（派活单/验收单/日志/产出）会一并删除，不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret == QMessageBox.Yes:
            engine.delete_task(self.cfg, task_id)
            self._remove_task_item(task_id)
            if self.current_task_id == task_id:
                self.on_new_task()
            self._tasks_sig = self._tasks_signature()

    def show_task(self, task_id):
        try:
            task = engine.get_task(self.cfg, task_id, max_log_bytes=256 * 1024)
        except Exception as err:  # noqa: BLE001
            self.append_message("系统", f"读取任务失败: {err}")
            return
        self.current_task_id = task_id
        self._viewed_task_sig = self._single_task_signature(task_id)
        holder = getattr(self, "_msg_holder", None)
        if holder is not None:
            holder.setUpdatesEnabled(False)
        self._bulk_messages += 1
        try:
            self._show_task_body(task_id, task)
        finally:
            self._bulk_messages -= 1
            if holder is not None:
                holder.setUpdatesEnabled(True)
        self._scroll_messages_to_bottom()

    def _show_task_body(self, task_id, task):
        status = task["status"]
        self.task_title.setText(status.get("title") or task_id)
        self.clear_messages()
        st = engine.normalize_status(status.get("status"))
        self.append_message(
            "系统",
            f"任务 {task_id} · 状态 {STATUS_LABELS.get(st, st)}"
            f" · 监工 {status.get('supervisorEmployeeId') or '-'}"
            f" · 执行 {status.get('executorEmployeeId') or '-'}"
            + (f" · 自动换人 {len(status['swaps'])} 次" if status.get("swaps") else ""))
        if task["brief"].strip():
            self.append_message("规划", "派活单 brief.md\n" + task["brief"].strip())
        if task["acceptance"].strip():
            self.append_message("规划", "验收单 acceptance.md\n" + task["acceptance"].strip())
        lines = task["log"].splitlines()
        if task.get("logTruncated"):
            self.append_message("系统", "日志文件较大，只显示末尾部分（完整日志在任务文件夹 log.txt）。")
            if len(lines) > 300:
                lines = lines[-300:]
        elif len(lines) > 300:
            self.append_message("系统", f"日志共 {len(lines)} 行，只显示最后 300 行（完整日志在任务文件夹 log.txt）。")
            lines = lines[-300:]
        for line in lines:
            self.append_log_line(line)
        self.refresh_station_view(status=status)

    def on_new_task(self):
        self.current_task_id = None
        self.task_title.setText("新任务")
        self.title_edit.clear()
        self.brief_edit.clear()
        self.accept_edit.clear()
        self.clear_messages()
        self.append_message(
            "系统",
            "写好派活单和验收单，点「派活运行」。"
            f"监工会派活给执行员工并逐条验收，不合格打回重干（最多 {(self.cfg.get('settings') or {}).get('maxRounds') or 2} 轮），"
            "最后把 PASS / FAIL 和证据报给你。")
        self.title_edit.setFocus()
        self.refresh_station_view()

    def _toggle_advanced(self, on):
        self.advanced_box.setVisible(on)
        self.advanced_btn.setText("高级配置 ▴" if on else "高级配置 ▾")

    def on_quick_create(self):
        if self._running:
            return
        goal = self.quick_edit.text().strip()
        if not goal:
            self.quick_edit.setFocus()
            return
        title = goal[:24]
        brief = goal
        acceptance = ("1. 目标已完成，产物真实存在且可打开\n"
                      "2. 不改动目标范围之外的文件\n"
                      "3. 汇报产物路径与验证结果")
        self.title_edit.setText(title)
        self.brief_edit.setPlainText(brief)
        self.accept_edit.setPlainText(acceptance)
        self.on_run_composer()

    def on_run_composer(self):
        if self._running:
            return
        title = self.title_edit.text().strip() or "未命名任务"
        brief = self.brief_edit.toPlainText().strip()
        acceptance = self.accept_edit.toPlainText().strip()
        if not brief or not acceptance:
            QMessageBox.warning(self, "还差一点", "派活单和验收单都要写，监工才有活派、有标准验。")
            return
        if (self.cfg.get("safety") or {}).get("confirmBeforeRun"):
            ret = QMessageBox.question(
                self, "运行确认", f"确定运行任务「{title}」吗？将消耗监工与执行员工额度。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ret != QMessageBox.Yes:
                return
        status = engine.create_task(self.cfg, title, brief, acceptance)
        self.refresh_tasks(select_id=status["id"])
        self.show_task(status["id"])
        self._run_task(status["id"])

    def _run_task(self, task_id):
        self._running = True
        self._set_pulse_active(True)
        self.run_btn.setEnabled(False)
        self.run_btn.setText("运行中…")
        self.sup_combo.setEnabled(False)
        self.exec_combo.setEnabled(False)
        cfg = self.cfg
        self._start_worker(
            lambda log: engine.run_task(cfg, task_id, on_log=log),
            on_log=self.append_log_line,
            on_done=lambda status: self._run_done(task_id, status),
            on_fail=lambda e: self._run_failed(task_id, e))

    def _run_done(self, task_id, status):
        self._flush_pending_logs()
        self._running = False
        self._set_pulse_active(False)
        self.run_btn.setEnabled(True)
        self.run_btn.setText("运行")
        self.sup_combo.setEnabled(True)
        self.exec_combo.setEnabled(True)
        self.refresh_tasks(select_id=task_id)
        st = engine.normalize_status(status.get("status"))
        verdict = STATUS_LABELS.get(st, st)
        swaps = len(status.get("swaps") or [])
        self.append_message(
            "系统",
            f"任务结束：{verdict}（监工 {status.get('supervisorEmployeeId')} · "
            f"执行 {status.get('executorEmployeeId')} · 尝试 {len(status.get('attempts') or [])} 次"
            + (f" · 自动换人 {swaps} 次" if swaps else "") + "）")
        self.refresh_station_view(status=status)

    def _run_failed(self, task_id, err):
        self._flush_pending_logs()
        self._running = False
        self._set_pulse_active(False)
        self.run_btn.setEnabled(True)
        self.run_btn.setText("运行")
        self.sup_combo.setEnabled(True)
        self.exec_combo.setEnabled(True)
        self.refresh_tasks(select_id=task_id)
        self.append_message("系统", f"运行出错: {err}")
        self.refresh_station_view()

    # ---------- 员工额度 ----------
    def refresh_quota(self):
        """后台刷新额度（agy usage + 本地用量统计），不阻塞 UI、不占用任务线程。"""
        if self._quota_refreshing:
            return
        self._quota_refreshing = True
        if hasattr(self, "quota_panel"):
            self.quota_panel.set_loading(True)
        thread = QThread(self)
        worker = Worker(lambda _log: (engine.fetch_agy_quota(),
                                      engine.parse_usage_rollup()))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._quota_done)
        worker.failed.connect(self._quota_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        self._quota_thread = thread
        self._quota_worker = worker
        thread.start()

    def _quota_done(self, result):
        self._quota_refreshing = False
        quota, overview = result
        self._quota_cache = quota
        if hasattr(self, "status_quota_label"):
            try:
                groups = quota.get("groups") or []
                first = groups[0] if groups else {}
                rem = first.get("remainingPercent")
                self.status_quota_label.setText(
                    f"额度 {rem:.0f}%" if isinstance(rem, (int, float)) else "额度 —")
            except Exception:
                self.status_quota_label.setText("额度 —")
        if hasattr(self, "quota_panel"):
            self.quota_panel.set_loading(False)
            self.quota_panel.set_data(quota, overview)

    def _quota_failed(self, err):
        self._quota_refreshing = False
        if hasattr(self, "quota_panel"):
            self.quota_panel.set_loading(False)
            self.quota_panel.set_data(
                {"ok": False, "groups": [], "error": str(err)},
                engine.parse_usage_rollup())

    # ---------- 通用 ----------
    def _start_worker(self, fn, on_done, on_fail, on_log=None):
        thread = QThread(self)
        worker = Worker(fn)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        if on_log:
            worker.log.connect(on_log)
        worker.done.connect(on_done)
        worker.failed.connect(on_fail)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: setattr(self, "_thread", None))
        self._thread = thread
        self._worker = worker
        thread.start()

    def open_employees(self):
        self.open_settings("工位与员工")

    def open_settings(self, start_page=None):
        dialog = SettingsDialog(self, start_page)
        apply_dark_titlebar(dialog)
        apply_glass_backdrop(dialog, self.glass_enabled())
        dialog.exec_()
        self.refresh_role_combos()
        self.refresh_tasks()
        self.apply_glass_effect()
        if hasattr(self, "quota_panel"):
            self.quota_panel.refresh_workbuddy()

    def glass_enabled(self):
        return (self.cfg.get("settings") or {}).get("glassEffect") is True

    def apply_glass_effect(self):
        """按 settings.glassEffect 重刷全局样式表 + DWM 背景，切换即时生效。"""
        glass = self.glass_enabled()
        if self._applied_glass != (glass, CURRENT_THEME):
            self._applied_glass = (glass, CURRENT_THEME)
            app = QApplication.instance()
            if app is not None:
                app.setStyleSheet(build_style(glass))
            apply_dark_titlebar(self)
            apply_glass_backdrop(self, glass)
        if hasattr(self, "hint_label"):
            rounds = (self.cfg.get("settings") or {}).get("maxRounds") or 2
            self.hint_label.setText(
                f"监工派活给执行、验收打回（最多 {rounds} 轮），最后汇报 PASS/FAIL")


def apply_fluent_theme():
    """Fluent 明暗跟随当前主题（浅色主题用 LIGHT），主色用主题 accent。"""
    if not FLUENT:
        return
    try:
        setTheme(Theme.DARK if THEMES[CURRENT_THEME]["dark"] else Theme.LIGHT)
        setThemeColor(ACCENT_STRONG)
    except Exception:  # noqa: BLE001 - 主题设置失败不挡启动/保存
        pass


def apply_dark_titlebar(window):
    """Windows: 系统标题栏明暗跟随当前主题（深色主题深标题栏，
    macOS 浅色主题切回浅色，避免白底配黑顶栏）。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        value = ctypes.c_int(1 if THEMES[CURRENT_THEME]["dark"] else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+ / 旧版)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def apply_glass_backdrop(window, glass=True):
    """Windows 亚克力/云母背景（DWMWA_SYSTEMBACKDROP_TYPE=38）。

    3=Acrylic 优先，失败回退 2=Mica；关闭玻璃时设 1=None。
    窗口保持不透明深色（不设 WA_TranslucentBackground），保证文字可读
    与深色标题栏不回退；玻璃质感主要来自半透明 rgba 层叠样式。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        for value in ((3, 2) if glass else (1,)):
            result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 38, ctypes.byref(ctypes.c_int(value)),
                ctypes.sizeof(ctypes.c_int))
            if result == 0:  # S_OK
                break
    except Exception:
        pass


def apply_dark_palette(app):
    """主题调色板兜底（明暗随当前主题令牌）：QSS 覆盖不到的原生控件
    （QSpinBox 内部编辑框、消息框、回退版控件等）靠调色板拿浅色字，
    避免默认黑色文字压在深色底上。"""
    from PyQt5.QtGui import QColor, QPalette
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(BG_MAIN))
    palette.setColor(QPalette.WindowText, QColor(TEXT))
    palette.setColor(QPalette.Base, QColor(SURFACE))
    palette.setColor(QPalette.AlternateBase, QColor(BG_MAIN))
    palette.setColor(QPalette.Text, QColor(TEXT))
    palette.setColor(QPalette.Button, QColor(SURFACE))
    palette.setColor(QPalette.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.PlaceholderText, QColor(TEXT_DIM))
    palette.setColor(QPalette.Highlight, QColor(MUTED))
    palette.setColor(QPalette.Link, QColor(INFO_TEXT))
    palette.setColor(QPalette.LinkVisited, QColor(INFO_TEXT))
    palette.setColor(QPalette.HighlightedText, QColor(TEXT))
    palette.setColor(QPalette.ToolTipBase, QColor(SURFACE))
    palette.setColor(QPalette.ToolTipText, QColor(TEXT))
    app.setPalette(palette)


def main():
    install_crash_handlers()
    app = QApplication(sys.argv)
    try:
        engine.ensure_config()
        _cfg = engine.load_config()
    except Exception:
        _cfg = {}
    _settings = (_cfg.get("settings") or {})
    apply_theme(resolve_theme_name(_cfg))
    apply_fonts(_settings.get("fontFamily"), _settings.get("monoFontFamily"),
                _settings.get("fontScale", 1.0))
    apply_dark_palette(app)
    apply_fluent_theme()
    app.setFont(body_font(13))
    try:
        from pathlib import Path as _P
        _icon = _P(getattr(sys, "_MEIPASS", _P(__file__).resolve().parent)) / "icon.ico"
        if _icon.exists():
            app.setWindowIcon(QIcon(str(_icon)))
    except Exception:
        pass
    window = MainWindow()
    window.show()
    apply_dark_titlebar(window)
    apply_glass_backdrop(window, window.glass_enabled())
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
