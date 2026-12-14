"""三 Agent 闭环平台 - 原生桌面界面（PyQt5）

Codex 桌面端风格布局：左侧深色边栏（新任务 + 任务历史 + 员工健康），
右侧主区（顶部工位 pill 下拉一键换人、中间对话式日志流、底部圆角输入框）。
纯原生控件，无网页/HTML。打包：build.bat（PyInstaller --onefile --windowed）。
"""
import sys

from PyQt5.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel,
    QInputDialog, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMenu, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QTabWidget, QTextEdit, QVBoxLayout,
    QWidget,
)

import engine

# ---- 配色（仿 Codex 深色：边栏更深、主区稍浅）----
BG_MAIN = "#212121"
BG_SIDEBAR = "#171717"
BG_CARD = "#2a2a2a"
BG_HOVER = "#2f2f2f"
BG_COMPOSER = "#2a2a2a"
BORDER = "#3a3a3a"
TEXT = "#ececec"
TEXT_DIM = "#9b9b9b"
ACCENT = "#4a6fa5"
ACCENT_HOVER = "#5a80b8"
GREEN = "#4caf7d"
RED = "#e05d5d"
AMBER = "#e0a83c"
GRAY = "#6e6e6e"

STATUS_COLORS = {"pass": GREEN, "fail": RED, "error": RED,
                 "running": AMBER, "created": GRAY}
STATUS_LABELS = {"pass": "PASS", "fail": "FAIL", "error": "出错",
                 "running": "运行中", "created": "待运行"}
ROLE_COLORS = {"系统": TEXT_DIM, "规划": "#8ab4f8", "监工": "#c39bd3",
               "执行": "#7fc8a9", "老板": "#e0a83c"}

STYLE = f"""
QMainWindow, QWidget {{ background: {BG_MAIN}; color: {TEXT};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px; }}
QFrame#sidebar {{ background: {BG_SIDEBAR}; border: none; }}
QFrame#sidebar QLabel, QFrame#sidebar QListWidget {{ background: transparent; }}
QLabel#appTitle {{ font-size: 16px; font-weight: bold; }}
QLabel#dim {{ color: {TEXT_DIM}; font-size: 12px; }}
QPushButton {{ background: {BG_CARD}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 10px; padding: 7px 14px; }}
QPushButton:hover {{ background: {BG_HOVER}; }}
QPushButton:disabled {{ color: {GRAY}; }}
QPushButton#newTask {{ background: {ACCENT}; color: #ffffff; font-weight: bold;
    border: none; border-radius: 12px; padding: 10px; text-align: left; }}
QPushButton#newTask:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#runBtn {{ background: {ACCENT}; color: #ffffff; font-weight: bold;
    border: none; border-radius: 16px; padding: 8px 22px; }}
QPushButton#runBtn:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#runBtn:disabled {{ background: #4a4a4a; color: {TEXT_DIM}; }}
QListWidget {{ border: none; outline: none; }}
QListWidget::item {{ border-radius: 10px; padding: 4px 6px; }}
QListWidget::item:hover {{ background: {BG_HOVER}; }}
QListWidget::item:selected {{ background: {BG_CARD}; }}
QComboBox {{ background: {BG_CARD}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 15px; padding: 5px 12px; min-height: 20px; }}
QComboBox:hover {{ background: {BG_HOVER}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{ background: {BG_CARD}; color: {TEXT};
    border: 1px solid {BORDER}; border-radius: 10px; outline: none;
    selection-background-color: {BG_HOVER}; }}
QLineEdit, QTextEdit {{ background: transparent; color: {TEXT}; border: none; }}
QFrame#composer {{ background: {BG_COMPOSER}; border: 1px solid {BORDER};
    border-radius: 18px; }}
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{ background: transparent; color: {TEXT_DIM}; padding: 4px 12px;
    border: none; border-radius: 8px; }}
QTabBar::tab:selected {{ background: {BG_HOVER}; color: {TEXT}; }}
QFrame#msg {{ background: transparent; border: none; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; }}
QScrollBar::handle:vertical {{ background: #4a4a4a; border-radius: 4px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QDialog {{ background: {BG_MAIN}; }}
QDialog QLineEdit {{ background: {BG_CARD}; border: 1px solid {BORDER};
    border-radius: 8px; padding: 5px 8px; }}
QDialog QTextEdit {{ background: {BG_CARD}; border: 1px solid {BORDER};
    border-radius: 8px; }}
QCheckBox {{ spacing: 6px; }}
"""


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


def dot_label(color):
    lab = QLabel("●")
    lab.setStyleSheet(f"color: {color}; font-size: 10px; background: transparent;")
    lab.setFixedWidth(14)
    return lab


class EmployeesDialog(QDialog):
    """员工库：健康状态、到期日、命令/模型/思考档编辑、启用开关。"""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.cfg = window.cfg
        self.setWindowTitle("工位与员工")
        self.resize(720, 520)
        self._current_id = None

        layout = QHBoxLayout(self)
        self.list = QListWidget()
        self.list.setFixedWidth(220)
        for emp in self.cfg["employees"]:
            self.list.addItem(QListWidgetItem(f"{emp['name']}\n{emp['id']} · {emp['type']}"))
        self.list.currentRowChanged.connect(self._load)
        layout.addWidget(self.list)

        form = QVBoxLayout()
        self.health_label = QLabel("健康状态：未检查")
        self.health_label.setObjectName("dim")
        form.addWidget(self.health_label)

        def field(label):
            form.addWidget(QLabel(label))
            edit = QLineEdit()
            form.addWidget(edit)
            return edit

        self.f_name = field("名称")
        self.f_enabled = QCheckBox("启用")
        form.addWidget(self.f_enabled)
        self.f_expiry = field("会员到期日（自己填，如 2027-01-31）")
        self.f_command = field("命令模板（{prompt}/{model}/{effort} 占位符）")
        row = QHBoxLayout()
        self.f_model = QLineEdit(); self.f_model.setPlaceholderText("模型")
        self.f_effort = QLineEdit(); self.f_effort.setPlaceholderText("思考档")
        row.addWidget(self.f_model); row.addWidget(self.f_effort)
        form.addLayout(row)
        self.f_health = field("健康检查命令")
        self.f_base_url = field("API baseUrl（仅 API 型）")
        self.f_key_env = field("API Key 环境变量名（仅 API 型，Key 本身绝不填这里）")
        form.addWidget(QLabel("备注"))
        self.f_notes = QTextEdit()
        self.f_notes.setFixedHeight(70)
        form.addWidget(self.f_notes)

        btn_row = QHBoxLayout()
        save_btn = QPushButton("保存")
        save_btn.clicked.connect(self._save)
        health_btn = QPushButton("健康检查全部")
        health_btn.clicked.connect(lambda: self.window.refresh_health())
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(save_btn); btn_row.addWidget(health_btn)
        btn_row.addStretch(1); btn_row.addWidget(close_btn)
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
        self.window.refresh_role_combos()
        self.window.refresh_health_dots()
        QMessageBox.information(self, "已保存", f"员工 {emp['id']} 的设置已保存到 config.json")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        engine.ensure_config()
        self.cfg = engine.load_config()
        self.health_cache = {}   # employeeId -> (ok, detail)
        self.current_task_id = None
        self._refreshing = False
        self._thread = None
        self._worker = None
        self._running = False

        self.setWindowTitle("三 Agent 闭环平台")
        self.resize(1180, 760)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addWidget(self._build_main(), 1)
        self.setCentralWidget(central)

        self.refresh_role_combos()
        self.refresh_tasks()
        self.refresh_health()

    # ---------- 布局 ----------
    def _build_sidebar(self):
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(264)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(14, 16, 14, 14)
        lay.setSpacing(10)

        title = QLabel("三 Agent 闭环")
        title.setObjectName("appTitle")
        lay.addWidget(title)
        sub = QLabel("你当老板 · 工位固定 · 员工可换")
        sub.setObjectName("dim")
        lay.addWidget(sub)

        new_btn = QPushButton("＋  新任务")
        new_btn.setObjectName("newTask")
        new_btn.clicked.connect(self.on_new_task)
        lay.addWidget(new_btn)

        hist_row = QHBoxLayout()
        hist = QLabel("任务历史")
        hist.setObjectName("dim")
        hist_row.addWidget(hist)
        hist_row.addStretch(1)
        self.show_archived = QCheckBox("已归档")
        self.show_archived.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        self.show_archived.stateChanged.connect(lambda _s: self.refresh_tasks())
        hist_row.addWidget(self.show_archived)
        lay.addLayout(hist_row)
        self.task_list = QListWidget()
        self.task_list.currentItemChanged.connect(self.on_task_selected)
        self.task_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.task_list.customContextMenuRequested.connect(self.on_task_context_menu)
        lay.addWidget(self.task_list, 1)

        lay.addWidget(QLabel("员工健康"))
        self.health_box = QVBoxLayout()
        self.health_box.setSpacing(3)
        lay.addLayout(self.health_box)

        emp_btn = QPushButton("工位与员工")
        emp_btn.clicked.connect(self.open_employees)
        lay.addWidget(emp_btn)
        return side

    def _build_main(self):
        main = QWidget()
        lay = QVBoxLayout(main)
        lay.setContentsMargins(18, 12, 18, 16)
        lay.setSpacing(10)

        top = QHBoxLayout()
        self.task_title = QLabel("新任务")
        self.task_title.setFont(QFont("Microsoft YaHei UI", 13, QFont.Bold))
        top.addWidget(self.task_title)
        top.addStretch(1)
        top.addWidget(QLabel("监工"))
        self.sup_combo = QComboBox()
        self.sup_combo.currentIndexChanged.connect(
            lambda _i: self.on_swap("supervisor", self.sup_combo))
        top.addWidget(self.sup_combo)
        top.addWidget(QLabel("执行"))
        self.exec_combo = QComboBox()
        self.exec_combo.currentIndexChanged.connect(
            lambda _i: self.on_swap("executor", self.exec_combo))
        top.addWidget(self.exec_combo)
        health_btn = QPushButton("健康检查")
        health_btn.clicked.connect(self.refresh_health)
        top.addWidget(health_btn)
        lay.addLayout(top)

        # 对话式日志流
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        holder = QWidget()
        self.msg_layout = QVBoxLayout(holder)
        self.msg_layout.setContentsMargins(4, 4, 4, 4)
        self.msg_layout.setSpacing(14)
        self.msg_layout.addStretch(1)
        self.scroll.setWidget(holder)
        lay.addWidget(self.scroll, 1)

        # 底部圆角输入框（仿 Codex composer）
        composer = QFrame()
        composer.setObjectName("composer")
        clay = QVBoxLayout(composer)
        clay.setContentsMargins(14, 10, 14, 10)
        clay.setSpacing(6)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("任务标题")
        clay.addWidget(self.title_edit)
        self.tabs = QTabWidget()
        self.brief_edit = QTextEdit()
        self.brief_edit.setPlaceholderText("派活单：要做什么、产出什么、禁区（写清范围，范围就是安全边界）")
        self.brief_edit.setFixedHeight(84)
        self.accept_edit = QTextEdit()
        self.accept_edit.setPlaceholderText("验收单：逐条可验证的标准，监工按这个验收打回")
        self.accept_edit.setFixedHeight(84)
        self.tabs.addTab(self.brief_edit, "派活单")
        self.tabs.addTab(self.accept_edit, "验收单")
        clay.addWidget(self.tabs)
        btn_row = QHBoxLayout()
        hint = QLabel("监工派活给执行、验收打回（最多 2 轮），最后汇报 PASS/FAIL")
        hint.setObjectName("dim")
        btn_row.addWidget(hint)
        btn_row.addStretch(1)
        self.run_btn = QPushButton("运行")
        self.run_btn.setObjectName("runBtn")
        self.run_btn.clicked.connect(self.on_run_composer)
        btn_row.addWidget(self.run_btn)
        clay.addLayout(btn_row)
        lay.addWidget(composer)
        return main

    # ---------- 消息流 ----------
    def clear_messages(self):
        while self.msg_layout.count() > 1:
            item = self.msg_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def append_message(self, role, text):
        text = (text or "").rstrip()
        if not text:
            return
        frame = QFrame()
        frame.setObjectName("msg")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        head = QLabel(role)
        head.setStyleSheet(
            f"color: {ROLE_COLORS.get(role, TEXT_DIM)}; font-weight: bold; font-size: 12px;")
        body = QLabel(text)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addWidget(head)
        lay.addWidget(body)
        self.msg_layout.insertWidget(self.msg_layout.count() - 1, frame)
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def append_log_line(self, line):
        line = line.rstrip("\n")
        if not line.strip():
            return
        if line.startswith("---") or line.startswith("[") or line.startswith("结果:") \
                or line.startswith("自动换人"):
            self.append_message("系统", line)
        else:
            self.append_message("监工", line)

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
        while self.health_box.count():
            item = self.health_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    sub = item.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        for emp in self.cfg["employees"]:
            row = QHBoxLayout()
            ok = self.health_cache.get(emp["id"], (None, ""))[0]
            color = GREEN if ok else (RED if ok is False else GRAY)
            row.addWidget(dot_label(color))
            name = QLabel(emp["id"] + (f" · 到期 {emp['expiryDate']}" if emp.get("expiryDate") else ""))
            name.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px; background: transparent;")
            row.addWidget(name)
            row.addStretch(1)
            self.health_box.addLayout(row)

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

    # ---------- 任务 ----------
    def refresh_tasks(self, select_id=None):
        self._refreshing = True
        try:
            self.task_list.clear()
            for status in engine.list_tasks(self.cfg):
                if status.get("archived") and not self.show_archived.isChecked():
                    continue
                item = QListWidgetItem()
                item.setData(Qt.UserRole, status["id"])
                item.setData(Qt.UserRole + 1, status)
                row = QWidget()
                row.setStyleSheet("background: transparent;")
                lay = QHBoxLayout(row)
                lay.setContentsMargins(2, 2, 2, 2)
                lay.setSpacing(6)
                lay.addWidget(dot_label(STATUS_COLORS.get(status["status"], GRAY)))
                prefix = "★ " if status.get("pinned") else ""
                suffix = "（已归档）" if status.get("archived") else ""
                title = QLabel(prefix + (status.get("title") or status["id"]) + suffix)
                title.setStyleSheet("background: transparent;")
                lay.addWidget(title, 1)
                state = QLabel(STATUS_LABELS.get(status["status"], status["status"]))
                state.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px; background: transparent;")
                lay.addWidget(state)
                item.setSizeHint(row.sizeHint())
                self.task_list.addItem(item)
                self.task_list.setItemWidget(item, row)
                if status["id"] == select_id:
                    self.task_list.setCurrentItem(item)
        finally:
            self._refreshing = False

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
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {BG_CARD}; color: {TEXT}; border: 1px solid {BORDER};"
            f" border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 22px; border-radius: 6px; }}"
            f"QMenu::item:selected {{ background: {BG_HOVER}; }}")
        act_pin = menu.addAction("取消置顶" if status.get("pinned") else "置顶")
        act_rename = menu.addAction("重命名")
        act_archive = menu.addAction("取消归档" if status.get("archived") else "归档")
        menu.addSeparator()
        act_delete = menu.addAction("删除")
        chosen = menu.exec_(self.task_list.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_pin:
            engine.update_task_meta(self.cfg, task_id, pinned=not status.get("pinned"))
            self.refresh_tasks(select_id=task_id)
        elif chosen is act_archive:
            engine.update_task_meta(self.cfg, task_id, archived=not status.get("archived"))
            self.refresh_tasks()
        elif chosen is act_rename:
            name, ok = QInputDialog.getText(
                self, "重命名任务", "新名称：", text=status.get("title") or "")
            if ok and name.strip():
                engine.update_task_meta(self.cfg, task_id, title=name.strip())
                if self.current_task_id == task_id:
                    self.task_title.setText(name.strip())
                self.refresh_tasks(select_id=task_id)
        elif chosen is act_delete:
            if self._running and self.current_task_id == task_id:
                QMessageBox.warning(self, "正在运行", "这个任务正在运行，先等它跑完再删。")
                return
            ret = QMessageBox.question(
                self, "删除任务",
                f"确定删除「{status.get('title') or task_id}」吗？\n任务文件夹（派活单/验收单/日志/产出）会一并删除，不可恢复。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret == QMessageBox.Yes:
                engine.delete_task(self.cfg, task_id)
                if self.current_task_id == task_id:
                    self.on_new_task()
                self.refresh_tasks()

    def show_task(self, task_id):
        try:
            task = engine.get_task(self.cfg, task_id)
        except Exception as err:  # noqa: BLE001
            self.append_message("系统", f"读取任务失败: {err}")
            return
        self.current_task_id = task_id
        status = task["status"]
        self.task_title.setText(status.get("title") or task_id)
        self.clear_messages()
        self.append_message(
            "系统",
            f"任务 {task_id} · 状态 {STATUS_LABELS.get(status['status'], status['status'])}"
            f" · 监工 {status.get('supervisorEmployeeId') or '-'}"
            f" · 执行 {status.get('executorEmployeeId') or '-'}"
            + (f" · 自动换人 {len(status['swaps'])} 次" if status.get("swaps") else ""))
        if task["brief"].strip():
            self.append_message("规划", "派活单 brief.md\n" + task["brief"].strip())
        if task["acceptance"].strip():
            self.append_message("规划", "验收单 acceptance.md\n" + task["acceptance"].strip())
        for line in task["log"].splitlines():
            self.append_log_line(line)

    def on_new_task(self):
        self.current_task_id = None
        self.task_title.setText("新任务")
        self.title_edit.clear()
        self.brief_edit.clear()
        self.accept_edit.clear()
        self.clear_messages()
        self.append_message(
            "系统",
            "在下方写派活单和验收单，点「运行」：监工会派活给执行员工、逐条验收，"
            "不合格打回重干（最多 2 轮）。顶部下拉可一键换监工/执行员工。")
        self.title_edit.setFocus()

    def on_run_composer(self):
        if self._running:
            return
        title = self.title_edit.text().strip() or "未命名任务"
        brief = self.brief_edit.toPlainText().strip()
        acceptance = self.accept_edit.toPlainText().strip()
        if not brief or not acceptance:
            QMessageBox.warning(self, "还差一点", "派活单和验收单都要写，监工才有活派、有标准验。")
            return
        status = engine.create_task(self.cfg, title, brief, acceptance)
        self.refresh_tasks(select_id=status["id"])
        self.show_task(status["id"])
        self._run_task(status["id"])

    def _run_task(self, task_id):
        self._running = True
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
        self._running = False
        self.run_btn.setEnabled(True)
        self.run_btn.setText("运行")
        self.sup_combo.setEnabled(True)
        self.exec_combo.setEnabled(True)
        self.refresh_tasks(select_id=task_id)
        verdict = STATUS_LABELS.get(status["status"], status["status"])
        swaps = len(status.get("swaps") or [])
        self.append_message(
            "系统",
            f"任务结束：{verdict}（监工 {status.get('supervisorEmployeeId')} · "
            f"执行 {status.get('executorEmployeeId')} · 尝试 {len(status.get('attempts') or [])} 次"
            + (f" · 自动换人 {swaps} 次" if swaps else "") + "）")

    def _run_failed(self, task_id, err):
        self._running = False
        self.run_btn.setEnabled(True)
        self.run_btn.setText("运行")
        self.sup_combo.setEnabled(True)
        self.exec_combo.setEnabled(True)
        self.refresh_tasks(select_id=task_id)
        self.append_message("系统", f"运行出错: {err}")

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
        EmployeesDialog(self).exec_()
        self.refresh_role_combos()
        self.refresh_health_dots()


def apply_dark_titlebar(window):
    """Windows: 把系统标题栏切成深色，和界面融为一体。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+ / 旧版)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def main():
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = MainWindow()
    window.show()
    apply_dark_titlebar(window)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
