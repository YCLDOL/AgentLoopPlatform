"""v3.4 网页前端桥接层（pywebview js_api）。

纪律：
- 只映射 engine 现有函数，不写第二套业务逻辑；状态判断/验真都在 engine。
- js_api 方法跑在独立线程：共享状态（cfg/运行集合/额度缓存）一律加锁。
- 长任务（run_task / 额度 / 健康检查）后台线程跑，事件经 evaluate_js 推送，
  不阻塞 js_api 调用；同一任务防重入。
- apply_decision 失败不改状态、原样把 detail 报给前端；成功且需要继续跑的
  动作（approve / switch_employee / retry）才真正启动 run_task。决策后配置
  落盘失败不静默：明确报错且不自动续跑，等人工确认。
- create_task 的员工/权限选择是任务级快照（overrides 传 engine），
  不改全局 cfg、不落盘；全局角色只在设置里改。
- v3.4 任务强度分级只透传：create_task 把 adv.intensity 原样传
  engine（无则 None 走规则粗算），update_intensity 映射
  engine.update_task_intensity，get_task 把 status.intensity 原样
  带出；分级校验/粗算/推荐员工全在 engine，桥接层不重算，
  校验失败显式返回 ok False，不假装成功。
- 配置保存事务化（v3.0.1）：改 cfg 的路径一律先在候选副本上校验/变更，
  写盘成功才替换内存 self.cfg；写盘失败保留旧内存配置并明确报错，
  不出现内存新、磁盘旧的不一致。
- 团队记忆（memory 模块）/员工就绪（engine.employee_readiness）为 v2.9
  后端契约，缺失时 getattr 降级返回空结果+error，不让桥接层崩。
"""
import copy
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import engine

try:
    import memory  # 团队记忆模块；缺失时 team_memory 降级
except Exception:  # noqa: BLE001 - 模块未落地/导入失败都不挡平台启动
    memory = None

try:
    import onboarding  # v3.0 新手引导模块；缺失时引导页降级
except Exception:  # noqa: BLE001
    onboarding = None

VERSION = "v3.5"
QUOTA_TTL = 60  # 秒；过期才后台刷新，状态栏先显旧值

_GLYPH = {"spinner": "◐", "question": "?", "check": "✓", "dot": "●"}
_LEGACY_THEME = {"porcelain": "macos_light"}

# v3.3.1 save_config 收紧（GPT v3.3 审查 P1）：桥接层只接受设置类
# 段的白名单键。employees/connectors/roles 整表一律拒绝（员工走
# add/update/delete/enable/disable 原子接口，工位走 swap_role/
# update_fallback_queue，连接器走手工改 config.json 或 Qt 版）；
# mcpServers 只许开关既有服务器的 enabled（网页端唯一用法），
# 新增/编辑/删除不经桥接层。现有网页 UI 实查：save_config 只传
# settings（主题/通用设置/侧栏宽）与 mcpServers（开关），故收紧
# 不影响现有保存路径，无需改 index.html 传参。
# 规格：键 -> ("bool",) / ("int", 下限, 上限) /
#       ("enum", {可选值}) / ("str", 是否须非空)
_SAVE_CONFIG_SPECS = {
    "settings": {
        "theme": ("enum", {"macos_dark", "macos_light"}),
        "approvalGate": ("bool",),
        "glassEffect": ("bool",),
        "quotaPanelCollapsed": ("bool",),
        "onboardingSampleDone": ("bool",),
        "maxRounds": ("int", 1, 99),
        "reviewMaxRounds": ("int", 0, 99),
        "sidebarWidth": ("int", 200, 480),
        "healthTimeoutMs": ("int", 1000, 3600000),
        "taskTimeoutMs": ("int", 1000, 86400000),
        "maxPromptChars": ("int", 1000, 10000000),
        "tasksDir": ("str", True),
    },
    "browser": {
        "choice": ("enum", {"system", "chrome", "edge", "custom"}),
        "executablePath": ("str", False),
        "headless": ("bool",),
        "userDataDir": ("str", False),
    },
    "safety": {
        "forbidDelete": ("bool",),
        "confirmBeforeRun": ("bool",),
    },
}
_SAVE_CONFIG_REJECTED = {
    "employees": "员工不许整表保存：增删改启停请走员工原子接口"
                 "（add_employee/update_employee/delete_employee/"
                 "enable_employee/disable_employee）",
    "connectors": "连接器不许整表保存：请手工改 config.json 的 "
                  "connectors 或用 Qt 版编辑",
    "roles": "工位不许整表保存：换人请走 swap_role，替补队列请走 "
             "update_fallback_queue",
}


def _validate_save_config_section(section, value):
    """settings/browser/safety 白名单校验，返回错误字符串或 None。"""
    if not isinstance(value, dict):
        return f"配置段 {section} 必须是对象"
    spec = _SAVE_CONFIG_SPECS[section]
    for key, item in value.items():
        if engine.is_secret_field_name(key):
            return (f"{section}.{key} 疑似存放密钥，配置里不许存密钥；"
                    "请用环境变量名引用")
        if key not in spec:
            return (f"{section} 含不允许保存的键 {key!r}"
                    f"（只许 {'、'.join(sorted(spec))}）")
        kind = spec[key][0]
        if kind == "bool" and not isinstance(item, bool):
            return f"{section}.{key} 必须是布尔值"
        if kind == "int" and (isinstance(item, bool)
                              or not isinstance(item, int)
                              or not spec[key][1] <= item <= spec[key][2]):
            return (f"{section}.{key} 必须是 "
                    f"{spec[key][1]}..{spec[key][2]} 的整数")
        if kind == "enum" and item not in spec[key][1]:
            return (f"{section}.{key} 只许 "
                    f"{'/'.join(sorted(spec[key][1]))}")
        if kind == "str" and (not isinstance(item, str)
                              or (spec[key][1] and not item.strip())
                              or len(item) > 1000):
            return f"{section}.{key} 必须是字符串"
        if isinstance(item, str) and engine.looks_like_secret(item):
            return (f"{section}.{key} 的值疑似密钥，拒绝保存；"
                    "密钥请放系统环境变量")
    return None


def _validate_mcp_toggle(current, proposed):
    """mcpServers 只许开关：与当前配置同序同内容，仅 enabled 可变。

    这样网页端开关照常工作，但经桥接层新增服务器、改 command/
    args/env、塞 apiKey 等字段一律拒绝（与当前不一致即拒），
    不引入新内容。返回错误字符串或 None。
    """
    if not isinstance(proposed, list):
        return "mcpServers 必须是列表"
    current = current or []
    if len(proposed) != len(current):
        return ("MCP 服务器不许经 save_config 增删：新增/删除请手工"
                "改 config.json 的 mcpServers 或用 Qt 版编辑，"
                "网页端只许开关启用状态")
    for old, new in zip(current, proposed):
        if not isinstance(new, dict):
            return "mcpServers 条目必须是对象"
        if "enabled" in new and not isinstance(new["enabled"], bool):
            return "MCP 服务器 enabled 必须是布尔值"
        old_rest = {k: v for k, v in (old or {}).items()
                    if k != "enabled"}
        new_rest = {k: v for k, v in new.items() if k != "enabled"}
        if new_rest != old_rest:
            return ("MCP 服务器不许经 save_config 编辑：command/args/"
                    "env 等字段变更请手工改 config.json 或用 Qt 版，"
                    "网页端只许开关启用状态")
    return None


def _parse_iso(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _fmt_time(s):
    dt = _parse_iso(s)
    if dt is None:
        return ""
    local = dt.astimezone()
    today = datetime.now().astimezone().date()
    if local.date() == today:
        return local.strftime("%H:%M")
    return local.strftime("%m-%d %H:%M")


def _elapsed_text(status):
    start = _parse_iso(status.get("createdAt"))
    st = engine.normalize_status(status.get("status"))
    if st in ("completed", "failed", "rejected"):
        end = _parse_iso(status.get("updatedAt"))
    else:
        end = datetime.now(timezone.utc)
    if not start or not end:
        return ""
    secs = max(0, int((end - start).total_seconds()))
    if secs < 60:
        dur = f"{secs} 秒"
    elif secs < 3600:
        dur = f"{secs // 60} 分 {secs % 60:02d} 秒"
    else:
        dur = f"{secs // 3600} 小时 {(secs % 3600) // 60} 分"
    return ("用时 " if st in ("completed", "failed", "rejected") else "已运行 ") + dur


_JOB_HANDLE = None  # Job 句柄必须常驻：关掉它会立刻触发 KILL_ON_JOB_CLOSE

# v3.3.1 切片3：进程清理保护状态可查（此前失败只留 stderr、fail-open，
# 用户无从知道保护没生效）。三态：enabled 已启用 / unavailable 不可用
# （Windows 上未启用或启用失败）/ not_applicable 非 Windows 不适用。
# 状态只反映本进程实际结果，不阻断使用；前端状态栏+设置「关于」展示，
# unavailable 时明显提示。detail 只含失败原因，不含任何密钥/路径敏感值。
_JOB_STATE = {"attempted": False, "detail": ""}
_JOB_LOCK = threading.Lock()
_JOB_LABELS = {"enabled": "已启用", "unavailable": "不可用",
               "not_applicable": "非 Windows 不适用"}


def _set_job_state(attempted, detail):
    with _JOB_LOCK:
        _JOB_STATE["attempted"] = bool(attempted)
        _JOB_STATE["detail"] = str(detail or "")


def process_cleanup_status():
    """进程清理保护三态：{status, label, detail}，供 get_state 带出。

    Windows 上尚未调用 set_kill_on_close_job 时保护同样没生效，
    按 unavailable 报（detail 说明未启用），不假装已启用。
    """
    if os.name != "nt":
        return {"status": "not_applicable",
                "label": _JOB_LABELS["not_applicable"],
                "detail": "当前系统非 Windows，Job Object 进程清理"
                          "保护不适用"}
    if _JOB_HANDLE is not None:
        return {"status": "enabled", "label": _JOB_LABELS["enabled"],
                "detail": "平台退出时系统会终止员工进程树，不留孤儿进程"}
    with _JOB_LOCK:
        attempted = _JOB_STATE["attempted"]
        detail = _JOB_STATE["detail"]
    if not attempted:
        detail = "尚未启用（启动入口未成功建立 Job Object），平台退出后" \
                 "员工进程可能残留，需手动检查"
    elif not detail:
        detail = "Job Object 建立失败，平台退出后员工进程可能残留，" \
                 "需手动检查"
    return {"status": "unavailable",
            "label": _JOB_LABELS["unavailable"], "detail": detail}


def set_kill_on_close_job():
    """Windows：把当前进程加入设了 KILL_ON_JOB_CLOSE 的 Job Object。

    之后平台进程退出（或 Job 句柄被关）时，系统会终止 Job 内全部进程。
    员工子进程由 engine 以普通 subprocess.Popen 派生（无
    CREATE_BREAKAWAY_FROM_JOB），默认继承本进程的 Job，因此平台退出时
    员工进程树会被系统一并杀掉，不留孤儿。正常运行期间 Job 不做任何事。
    非 Windows / 任何一步失败：返回 False 并 log，不挡启动（fail-open），
    但结果记入 process_cleanup_status()，前端可见，不再只留 stderr。
    注意：句柄存模块全局永不关闭——提前关句柄等于提前触发杀进程。
    """
    global _JOB_HANDLE
    if _JOB_HANDLE is not None:
        _set_job_state(True, "")
        return True
    if os.name != "nt":
        _set_job_state(True, "")
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount",
                "OtherOperationCount", "ReadTransferCount",
                "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW 失败")
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # 9 = JobObjectExtendedLimitInformation
        if not kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            kernel32.CloseHandle(job)  # 还没有进程入 Job，关句柄无副作用
            raise OSError(err, "SetInformationJobObject 失败")
        if not kernel32.AssignProcessToJobObject(
                job, kernel32.GetCurrentProcess()):
            err = ctypes.get_last_error()
            kernel32.CloseHandle(job)  # 本进程没入 Job，关句柄无副作用
            raise OSError(err, "AssignProcessToJobObject 失败"
                          "（可能已在不允许嵌套的 Job 里）")
        _JOB_HANDLE = job  # 常驻不关，进程退出时系统回收并杀掉 Job 内进程树
        _set_job_state(True, "")
        return True
    except Exception as exc:  # noqa: BLE001 - 兜底机制失败不挡平台运行
        print(f"[bridge] Job Object kill-on-close 未生效：{exc}",
              file=sys.stderr)
        _set_job_state(True, f"Job Object 建立失败（{exc}），平台退出后"
                             "员工进程可能残留，需手动检查")
        return False


class Bridge:
    """pywebview js_api 对象。window 由 web_app 注入，用于事件推送。"""

    def __init__(self, config_path=None):
        self._lock = threading.RLock()
        self._config_path = Path(config_path) if config_path else engine.default_config_path()
        self.cfg = engine.load_config(self._config_path)
        self._window = None            # 主窗口
        self._windows = []             # 全部窗口（主+设置），事件推送到每个
        self._settings_window = None   # 设置独立窗口（单例）
        self._frontend_path = None     # index.html 路径，设置窗口同文件 ?view=settings
        self._running = set()          # 正在 run_task 的 task_id（防重入）
        self._quota_cache = None       # {at, result}
        self._quota_refreshing = False
        self._health_cache = None
        self._health_refreshing = False
        self._readiness_cache = None
        self._readiness_refreshing = False
        self._allow_close = False      # 关窗确认通过后放行 closing 事件
        self._close_prompt_open = False  # 确认框已弹出，防重复点 X 叠框
        self._last_push = 0.0

    # ---------- 基础设施 ----------
    def set_window(self, window):
        self._window = window
        with self._lock:
            if window not in self._windows:
                self._windows.append(window)

    def set_frontend_path(self, path):
        self._frontend_path = Path(path)

    def _push(self, payload, throttle=0.0):
        with self._lock:
            windows = list(self._windows)
        if not windows:
            return
        now = time.time()
        if throttle and now - self._last_push < throttle:
            return
        self._last_push = now
        js = ("window.__bridgeEvent && window.__bridgeEvent(%s)"
              % json.dumps(payload, ensure_ascii=False))
        for window in windows:
            try:
                window.evaluate_js(js)
            except Exception:
                pass  # 窗口已关闭等，推送失败不影响任务

    # ---------- 设置独立窗口 ----------
    def open_settings_window(self, category=None):
        """第二个原生窗口加载同一 index.html 的设置模式，可拖出主窗口外。
        已开则聚焦并切到指定分类，不重复开。共享同一 Bridge 实例。"""
        with self._lock:
            existing = self._settings_window
        if existing is not None:
            alive = False
            for action in ("show", "restore"):
                try:
                    getattr(existing, action)()
                    alive = True
                except Exception:
                    pass
            if category:
                try:
                    existing.evaluate_js(
                        "window.__openSettingsCategory && "
                        "window.__openSettingsCategory(%s)"
                        % json.dumps(str(category)))
                    alive = True
                except Exception:
                    pass
            if alive:
                return {"ok": True, "focused": True}
            with self._lock:
                self._settings_window = None
                if existing in self._windows:
                    self._windows.remove(existing)
        if self._frontend_path is None:
            return {"ok": False, "error": "前端路径未注入"}
        try:
            import webview
            # WebView2 打开 file:///...?view=settings 会把查询串当文件名，
            # 报 ERR_FILE_NOT_FOUND。改用 html= 传内容并注入 view 标记。
            html = self._frontend_path.read_text(encoding="utf-8")
            inject = ("<script>window.__VIEW='settings';"
                      "window.__SETTINGS_CAT=%s;</script>"
                      % json.dumps(str(category) if category else None))
            if "<head>" in html:
                html = html.replace("<head>", "<head>" + inject, 1)
            else:
                html = inject + html
            window = webview.create_window(
                "AgentLoopPlatform 设置", html=html, js_api=self,
                width=920, height=680, min_size=(760, 520))
        except Exception as exc:
            return {"ok": False, "error": f"设置窗口没打开：{exc}"}
        with self._lock:
            self._settings_window = window
            self._windows.append(window)

        def _on_closed():
            with self._lock:
                if self._settings_window is window:
                    self._settings_window = None
                if window in self._windows:
                    self._windows.remove(window)
        try:
            window.events.closed += _on_closed
        except Exception:
            pass
        return {"ok": True, "focused": False}

    def close_settings_window(self):
        with self._lock:
            window = self._settings_window
        if window is None:
            return {"ok": True}
        try:
            window.destroy()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def _cfg_snapshot(self):
        with self._lock:
            return copy.deepcopy(self.cfg)

    def _commit_cfg_locked(self, candidate):
        """事务化提交候选配置：先写盘，成功才替换内存（调用方持锁）。

        engine.save_config 已是同目录临时文件+fsync+os.replace 原子写；
        写盘抛错时 self.cfg 原样保留，异常上抛由调用方明确报错。
        """
        engine.save_config(candidate, self._config_path)
        self.cfg = candidate

    def _employee_name(self, cfg, emp_id, fallback="—"):
        emp = engine.get_employee(cfg, emp_id) if emp_id else None
        if not emp:
            return fallback
        name = emp.get("name") or emp_id
        # 名字太长时取括号前/空格前的主名，工位卡放得下
        for sep in (" (", "（"):
            if sep in name:
                name = name.split(sep)[0]
        return name.strip() or emp_id

    def _role_employee(self, cfg, role):
        return (cfg.get("roles", {}).get(role) or {}).get("employeeId")

    def _theme(self, cfg):
        name = (cfg.get("settings") or {}).get("theme")
        if name in ("macos_dark", "macos_light"):
            return name
        if name in _LEGACY_THEME:
            return _LEGACY_THEME[name]
        if name:  # 其它旧深色主题
            return "macos_dark"
        return "macos_light"  # C 版默认浅色，不写回 config

    # ---------- 状态总览 ----------
    def get_state(self):
        cfg = self._cfg_snapshot()
        tasks = engine.list_tasks(cfg, self._config_path)
        needs = engine.needs_you_items(engine.tasks_root(cfg, self._config_path))
        need_ids = {it["task_id"] for it in needs}
        out = []
        archived_out = []
        heartbeat = "心跳 —"
        latest_hb = None
        for s in tasks:
            st = engine.normalize_status(s.get("status"))
            fr = engine.friendly_status(st, s.get("blockCause"))
            tone = fr["tone"]
            if tone == "neutral":
                tone = "blue" if st in ("running", "reviewing") else "grey"
            if s["id"] in need_ids and not s.get("archived"):
                group = "need"
            elif st in ("running", "reviewing"):
                group = "working"
            elif st == "completed":
                group = "done"
            else:
                group = "history"
            attempts = len(s.get("attempts") or [])
            meta_bits = [fr["label"]]
            if attempts:
                meta_bits.append(f"第 {attempts} 轮")
            if s.get("pinned"):
                meta_bits.append("置顶")
            if s.get("archived"):
                meta_bits.append("已归档")
            t = _fmt_time(s.get("updatedAt"))
            if t:
                meta_bits.append(t)
            entry = {
                "id": s["id"], "name": s.get("title") or s["id"],
                "status": st, "group": group,
                "friendly": {"label": fr["label"],
                             "glyph": _GLYPH.get(fr["glyph"], "●"),
                             "tone": tone},
                "meta": " · ".join(meta_bits),
                "badge": 1 if s["id"] in need_ids else 0,
                "pinned": bool(s.get("pinned")),
                "archived": bool(s.get("archived")),
            }
            # 归档任务不进主界面列表，单独给设置面板「已归档」区
            (archived_out if s.get("archived") else out).append(entry)
            hb = _parse_iso(s.get("heartbeatAt"))
            if hb and st in ("running", "reviewing"):
                if latest_hb is None or hb > latest_hb:
                    latest_hb = hb
        if latest_hb:
            age = max(0, int((datetime.now(timezone.utc) - latest_hb).total_seconds()))
            heartbeat = f"心跳正常 · {age} 秒前" if age < 90 else f"心跳 {age} 秒前"
        elif self._running:
            heartbeat = "心跳正常"
        try:
            sidebar_width = int((cfg.get("settings") or {}).get("sidebarWidth"))
        except (TypeError, ValueError):
            sidebar_width = 264
        return {
            "version": VERSION,
            "theme": self._theme(cfg),
            "sidebarWidth": max(200, min(480, sidebar_width)),
            "attention": {"total": len(out),
                          "need": sum(1 for t in out if t["badge"])},
            "quota": self._quota_view(cfg),
            "heartbeat": heartbeat,
            "tasks": out,
            "archived_tasks": archived_out,
            "employees": [{"id": e.get("id"), "name": self._employee_name(cfg, e.get("id")),
                           "type": e.get("type"), "enabled": e.get("enabled", True)}
                          for e in cfg.get("employees", [])],
            "roles": {r: self._role_employee(cfg, r)
                      for r in ("planner", "supervisor", "executor", "reviewer")},
            # 旧 env 待手动迁移清单（只含变量名），前端可提示用户
            # 把值设到系统环境变量；无待迁移时为空列表
            "envMigrationPending": engine.pending_env_migrations(cfg),
            # v3.3.1 切片3：进程清理保护三态（已启用/不可用/
            # 非 Windows 不适用），状态栏与设置「关于」展示
            "processCleanup": process_cleanup_status(),
            "running": sorted(self._running),
        }

    def list_tasks(self):
        return self.get_state()["tasks"]

    def needs_you_items(self):
        cfg = self._cfg_snapshot()
        return engine.needs_you_items(engine.tasks_root(cfg, self._config_path))

    # ---------- 任务详情 ----------
    def get_task(self, task_id):
        cfg = self._cfg_snapshot()
        try:
            task = engine.get_task(cfg, task_id, self._config_path,
                                   max_log_bytes=200_000)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        s = task["status"]
        st = engine.normalize_status(s.get("status"))
        d = Path(task["dir"])
        events = task["events"]
        needs = {it["task_id"]: it for it in
                 engine.needs_you_items(engine.tasks_root(cfg, self._config_path))}
        item = needs.get(task_id)
        decision = None
        if item:
            actions = []
            for a in item["actions"]:
                actions.append({
                    "id": a["id"], "label": a["label"],
                    "rec": a["id"] == item.get("recommended_action"),
                    "danger": a["id"] in ("terminate", "reject"),
                })
            decision = {"kind": item["kind"], "title": item["title"],
                        "reason": item["reason"], "actions": actions}
        return {
            "ok": True, "id": task_id, "name": s.get("title") or task_id,
            "status": st, "elapsed": _elapsed_text(s),
            "round": (f"第 {len(s.get('attempts') or [])} 轮"
                      if s.get("attempts") else "未开始"),
            "pinned": bool(s.get("pinned")), "archived": bool(s.get("archived")),
            "dir": task["dir"], "brief": task["brief"],
            "acceptance": task["acceptance"],
            "stations": self._stations(cfg, s, st, events, d),
            "messages": self._messages(cfg, s, st, task, events, d),
            "decision": decision,
            "events": [[_fmt_time(e.get("ts") or e.get("at") or e.get("time")),
                        e.get("type") or "",
                        self._event_detail(e)] for e in events[-200:]],
            "log": task["log"][-20000:],
            # v3.4 强度分级：status 里的原样带出（深拷贝防外部改动
            # 串到状态对象），旧任务无此字段给 None，前端显「未分级」
            "intensity": copy.deepcopy(s.get("intensity")),
            "memorySnapshot": self._memory_snapshot_view(d),
        }

    def _memory_snapshot_view(self, task_dir):
        """任务冻结的记忆快照（为什么员工知道这件事）：只读映射
        memory_snapshot.json，缺失/损坏返回 None，不假装有。"""
        try:
            snap = json.loads((Path(task_dir) / "memory_snapshot.json")
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(snap, dict):
            return None
        def slim(records):
            out = []
            for r in records or []:
                if not isinstance(r, dict):
                    continue
                out.append({k: r.get(k) for k in (
                    "id", "category", "text", "title", "goal", "outcome",
                    "source", "createdBy", "createdAt", "confidence",
                    "kind", "status", "taskId", "reviewedBy", "reviewedAt",
                    "supersedes", "supersededBy") if r.get(k) is not None})
            return out
        return {"frozenAt": snap.get("frozenAt"), "hash": snap.get("hash"),
                "version": snap.get("version"),
                "budget": snap.get("budget"),
                "truncated": bool(snap.get("truncated")),
                "project": slim(snap.get("project")),
                "task": slim(snap.get("task"))}

    def _event_detail(self, e):
        data = e.get("data") or {}
        bits = []
        for k in ("from", "to", "event", "detail", "verdict", "role",
                  "supervisor", "executor", "title"):
            if data.get(k):
                bits.append(f"{k}={data[k]}")
        if e.get("role"):
            bits.insert(0, str(e["role"]))
        return " ".join(str(b) for b in bits)[:160]

    def _stations(self, cfg, s, st, events, d):
        def emp(role, status_key=None):
            eid = (s.get(status_key) if status_key else None) \
                or self._role_employee(cfg, role)
            return self._employee_name(cfg, eid)

        types = [e.get("type") for e in events]
        review = {}
        try:
            review = json.loads((d / "review.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        verdict = review.get("verdict") or s.get("lastReviewVerdict")
        if st == "completed":
            sup = exe = rev = "done"
        elif st == "reviewing":
            sup, exe, rev = "done", "done", "now"
        elif st == "running":
            sup = "now"
            exe = "now" if "executor_dispatched" in types else "todo"
            rev = "todo"
        elif st in ("blocked", "waiting_approval"):
            sup, exe, rev = "wait", "todo", "todo"
            if "executor_reported" in types:
                exe = "done"
        elif st in ("failed", "interrupted", "rejected"):
            sup, exe, rev = "bad", "todo", "todo"
        else:
            sup = exe = rev = "todo"
        if verdict == "PASS":
            rev = "done"
        cause = {"quota_exhausted": "额度耗尽，暂停派活",
                 "review_max_rounds": "审查返工超限，等你仲裁"}.get(
                     s.get("blockCause"), "")
        return {
            "planner": {"state": "done", "emp": emp("planner"),
                        "desc": "已定目标与验收标准"},
            "supervisor": {"state": sup, "emp": emp("supervisor", "supervisorEmployeeId"),
                           "desc": cause or ("等你批准后开工" if st == "waiting_approval"
                                             else "拆活、派活、汇总")},
            "executor": {"state": exe, "emp": emp("executor", "executorEmployeeId"),
                         "desc": "按派活单执行并上报产物"},
            "reviewer": {"state": rev, "emp": emp("reviewer", "reviewerEmployeeId"),
                         "desc": f"审查结论 {verdict}" if verdict else "独立审查验收"},
        }

    def _messages(self, cfg, s, st, task, events, d):
        msgs = []
        if task["brief"].strip():
            msgs.append({"from": "me", "who": "老板",
                         "time": _fmt_time(s.get("createdAt")),
                         "text": task["brief"].strip()})
        if task["acceptance"].strip():
            msgs.append({
                "from": "supervisor",
                "who": "监工 " + self._employee_name(
                    cfg, s.get("supervisorEmployeeId")
                    or self._role_employee(cfg, "supervisor")),
                "time": _fmt_time(s.get("createdAt")),
                "text": "验收标准：\n" + task["acceptance"].strip()})
        # 执行产物（verified 优先，来自事件流的 executor_reported）
        files, seen = [], set()
        for e in events:
            if e.get("type") != "executor_reported":
                continue
            data = e.get("data") or {}
            for art in data.get("verifiedArtifacts") or []:
                p = art.get("path") or ""
                if p and p not in seen and art.get("exists", True):
                    seen.add(p)
                    files.append({"name": Path(p).name, "path": p,
                                  "verified": True})
            for item in data.get("claimedArtifacts") or []:
                p = item.get("path") if isinstance(item, dict) else item
                if p and str(p) not in seen:
                    seen.add(str(p))
                    files.append({"name": Path(str(p)).name, "path": str(p),
                                  "verified": False})
        if files:
            msgs.append({
                "from": "executor",
                "who": "执行 " + self._employee_name(
                    cfg, s.get("executorEmployeeId")
                    or self._role_employee(cfg, "executor")),
                "time": _fmt_time(s.get("updatedAt")),
                "text": "已上报产物（已验证的带标记）：", "files": files[:20]})
        # 老板留言
        try:
            for m in engine.list_inbox_messages(d):
                msgs.append({"from": "me", "who": "老板留言",
                             "time": _fmt_time(m.get("createdAt")),
                             "text": m.get("text") or ""})
        except Exception:
            pass
        # 审查结论
        try:
            review = json.loads((d / "review.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            review = None
        if review and review.get("verdict"):
            findings = review.get("findings") or []
            text = f"审查结论：{review['verdict']}"
            if findings:
                text += "\n" + "\n".join(f"- {f}" for f in findings[:10])
            msgs.append({
                "from": "reviewer",
                "who": "审查 " + self._employee_name(
                    cfg, s.get("reviewerEmployeeId")
                    or self._role_employee(cfg, "reviewer")),
                "time": _fmt_time(review.get("reviewedAt")),
                "text": text})
        if s.get("report"):
            msgs.append({
                "from": "supervisor",
                "who": "监工 " + self._employee_name(
                    cfg, s.get("supervisorEmployeeId")
                    or self._role_employee(cfg, "supervisor")),
                "time": _fmt_time(s.get("updatedAt")),
                "text": str(s["report"])[:4000]})
        # v3.5: 自动换人记录（监工/执行/审查替补）在详情可见
        for sw in s.get("swaps") or []:
            if not isinstance(sw, dict):
                continue
            role_name = {"supervisor": "监工", "executor": "执行",
                         "reviewer": "审查"}.get(sw.get("role"), sw.get("role") or "")
            text = (f"自动换人：{role_name} "
                    f"{self._employee_name(cfg, sw.get('from'))} -> "
                    f"{self._employee_name(cfg, sw.get('to'))}"
                    f"（{sw.get('reason') or ''}）")
            if sw.get("independenceWarning"):
                text += "\n警告：" + str(sw["independenceWarning"])
            msgs.append({"from": "supervisor", "who": "系统",
                         "time": _fmt_time(sw.get("at")), "text": text})
        if st == "failed" and s.get("failureReason"):
            msgs.append({"from": "supervisor", "who": "系统",
                         "time": _fmt_time(s.get("updatedAt")),
                         "text": "失败原因：" + str(s["failureReason"])})
        return msgs

    # ---------- 派活 / 运行 ----------
    def create_task(self, text, adv=None):
        """派活：高级配置只做任务级快照（overrides），不改全局 cfg。

        员工选择/权限闸门随任务走，engine.create_task 负责验真并快照；
        全局角色与 approvalGate 前后不变、不落盘。
        v3.4：adv.intensity 原样透传 engine（无则 None 走规则粗算），
        分级校验在 engine，非法显式 ok False、任务不创建。
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "先一句话说清目标"}
        adv = adv or {}
        roles = {}
        for role in ("planner", "supervisor", "executor", "reviewer"):
            want = adv.get(role)
            if want:
                roles[role] = want
        overrides = {}
        if roles:
            overrides["roles"] = roles
        perm = adv.get("permission")
        if perm is not None and perm != "":
            overrides["approvalGate"] = perm in ("高风险先问我", "manual", True)
        intensity = adv.get("intensity")
        cfg = self._cfg_snapshot()
        acceptance = ("1. 目标已完成，产物真实存在且可打开\n"
                      "2. 不改动目标范围之外的文件\n"
                      "3. 汇报产物路径与验证结果")
        kwargs = {"overrides": overrides or None, "intensity": intensity}
        warnings = []
        status = None
        # 旧 engine 尚无 overrides/intensity 参数（并行实现未落地）时
        # 逐个摘掉不支持的参数重试，并把没生效的选择明说；但用户
        # 显式给了 intensity 而引擎不支持时绝不静默丢弃——直接报错、
        # 不建任务。engine 内部其它 TypeError/校验错误原样报失败。
        for _ in range(3):
            try:
                status = engine.create_task(cfg, text[:24], text, acceptance,
                                            self._config_path, **kwargs)
                break
            except TypeError as exc:
                msg = str(exc)
                if "unexpected" not in msg:
                    return {"ok": False, "error": msg}
                if "'intensity'" in msg and "intensity" in kwargs:
                    if intensity is not None:
                        return {"ok": False,
                                "error": "当前引擎不支持任务强度分级，"
                                         "手动分级没有生效，任务未创建"}
                    del kwargs["intensity"]
                    warnings.append("当前引擎不支持强度分级粗算，"
                                    "本单未分级")
                    continue
                if "'overrides'" in msg and "overrides" in kwargs:
                    del kwargs["overrides"]
                    if overrides:
                        warnings.append("当前引擎不支持任务级员工/权限"
                                        "快照，本单按全局配置运行")
                    continue
                return {"ok": False, "error": msg}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if status is None:
            return {"ok": False, "error": "建任务失败：引擎参数不兼容"}
        run = self.run_task(status["id"])
        result = {"ok": True, "task_id": status["id"], "run": run}
        if warnings:
            result["warning"] = "；".join(warnings)
        return result

    def update_intensity(self, task_id, intensity):
        """改任务强度分级：映射 engine.update_task_intensity。

        成功返回规范化 intensity 并推 task_done 刷新事件（前端据此
        重拉详情）；引擎缺失/校验非法（ValueError 等）显式 ok False，
        不改状态、不假装成功。
        """
        fn = getattr(engine, "update_task_intensity", None)
        if fn is None:
            return {"ok": False,
                    "error": "当前引擎不支持修改任务强度分级，分级未改动"}
        cfg = self._cfg_snapshot()
        try:
            result = fn(cfg, task_id, intensity, self._config_path)
        except Exception as exc:  # noqa: BLE001 - 校验错误原样报前端
            return {"ok": False, "error": str(exc)}
        self._push({"type": "task_done", "task_id": task_id})
        return {"ok": True, "intensity": result}

    def run_task(self, task_id):
        with self._lock:
            if task_id in self._running:
                return {"ok": False, "error": "任务已经在运行了"}
            self._running.add(task_id)
            cfg = copy.deepcopy(self.cfg)

        def worker():
            try:
                engine.run_task(
                    cfg, task_id, self._config_path,
                    on_log=lambda line: self._push(
                        {"type": "log", "task_id": task_id,
                         "line": line.rstrip("\n")}, throttle=0.4))
            except Exception as exc:
                self._push({"type": "run_error", "task_id": task_id,
                            "error": str(exc)})
            finally:
                with self._lock:
                    self._running.discard(task_id)
                self._push({"type": "task_done", "task_id": task_id})

        threading.Thread(target=worker, name=f"run-{task_id}",
                         daemon=True).start()
        self._push({"type": "task_started", "task_id": task_id})
        return {"ok": True, "detail": "已开始运行"}

    def stop_task(self, task_id):
        """停止运行中任务：映射 engine.stop_task，验真后才报成功。"""
        cfg = self._cfg_snapshot()
        try:
            r = engine.stop_task(cfg, task_id, self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if r.get("ok"):
            self._push({"type": "task_done", "task_id": task_id})
        return r

    # ---------- 决策 / 留言 ----------
    def apply_decision(self, task_id, action_id):
        cfg = self._cfg_snapshot()
        try:
            d = engine.task_dir(cfg, task_id, self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        save_error = None
        with self._lock:
            # 候选副本传 engine：switch_employee 等动作对 cfg 的改动先落在
            # 候选上，决策成功且写盘成功才提交内存；决策失败/写盘失败都
            # 丢弃候选，内存 cfg 与磁盘保持一致的旧值
            candidate = copy.deepcopy(self.cfg)
            result = engine.apply_decision(d, action_id, candidate)
            if result.get("ok"):
                try:
                    self._commit_cfg_locked(candidate)
                except Exception as exc:
                    save_error = exc
        if save_error is not None:
            err = (f"配置保存失败：{save_error}。任务状态已切换，"
                   "但配置没有落盘（内存配置已保持旧值，未与磁盘脱节），"
                   "请人工确认后再继续；为安全起见没有自动续跑。")
            self._push({"type": "config_save_failed", "task_id": task_id,
                        "action": str(action_id), "error": err})
            return {"ok": False, "error": err, "detail": err,
                    "config_save_failed": True}
        if not result.get("ok"):
            # 验真失败：不改状态，前端明确报错
            return {"ok": False, "error": result.get("detail") or "没成功",
                    "detail": result.get("detail") or ""}
        action = str(action_id).split(":")[0].strip().lower()
        if action in ("approve", "switch_employee", "retry"):
            run = self.run_task(task_id)
            result = dict(result)
            result["run"] = run
        self._push({"type": "decision", "task_id": task_id, "action": action})
        return result

    def add_inbox_message(self, task_id, text):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "留言是空的"}
        cfg = self._cfg_snapshot()
        try:
            d = engine.task_dir(cfg, task_id, self._config_path)
            msg = engine.add_inbox_message(d, "supervisor", text)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "message_id": msg if isinstance(msg, str)
                else (msg or {}).get("messageId")}

    # ---------- 任务管理 ----------
    def update_task_meta(self, task_id, fields):
        fields = fields or {}
        allowed = {k: fields[k] for k in ("title", "pinned", "archived")
                   if k in fields}
        if not allowed:
            return {"ok": False, "error": "没有可更新的字段"}
        cfg = self._cfg_snapshot()
        try:
            engine.update_task_meta(cfg, task_id, self._config_path, **allowed)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._push({"type": "tasks_changed"})
        return {"ok": True}

    def delete_task(self, task_id):
        with self._lock:
            if task_id in self._running:
                return {"ok": False, "error": "任务正在运行，先等它结束"}
        cfg = self._cfg_snapshot()
        try:
            engine.delete_task(cfg, task_id, self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._push({"type": "tasks_changed"})
        return {"ok": True}

    def open_path(self, path):
        """打开产物文件/任务目录。只允许任务目录内的路径。"""
        cfg = self._cfg_snapshot()
        root = engine.tasks_root(cfg, self._config_path).resolve()
        try:
            p = Path(path).resolve()
            p.relative_to(root)
        except (ValueError, OSError):
            return {"ok": False, "error": "只能打开任务目录里的文件"}
        if not p.exists():
            return {"ok": False, "error": "文件不存在"}
        try:
            if os.name == "nt":
                os.startfile(str(p))  # noqa: S606 - 本地桌面打开产物
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(p)])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    # ---------- 员工 / 额度 ----------
    def health_all(self):
        """异步健康检查：立即返回缓存，后台刷新后推送。"""
        with self._lock:
            cached = self._health_cache
            if self._health_refreshing:
                return {"ok": True, "pending": True, "results": cached or []}
            self._health_refreshing = True
            cfg = copy.deepcopy(self.cfg)

        def worker():
            try:
                results = engine.health_all(cfg)
            except Exception as exc:
                results = [{"id": "*", "ok": False, "detail": str(exc)}]
            with self._lock:
                self._health_cache = results
                self._health_refreshing = False
            self._push({"type": "health", "results": results})

        threading.Thread(target=worker, name="health-all", daemon=True).start()
        return {"ok": True, "pending": True, "results": cached or []}

    def swap_role(self, role, employee_id):
        with self._lock:
            # engine.swap_role 原地改 cfg：先改候选副本，写盘成功才提交，
            # 校验失败/写盘失败都不动内存旧配置
            candidate = copy.deepcopy(self.cfg)
            try:
                info = engine.swap_role(candidate, role, employee_id)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            try:
                self._commit_cfg_locked(candidate)
            except Exception as exc:
                return {"ok": False,
                        "error": f"配置保存失败：{exc}。换人未生效，"
                                 "内存与磁盘配置均保持原样。"}
            self._audit_locked(info)
        self._push({"type": "config"})
        return {"ok": True, "info": info}

    # ---------- v3.1 员工管理（只映射 engine 原子接口） ----------
    def _audit_locked(self, info):
        """事务提交成功后落 config 审计；审计失败只加 warning，
        不回滚已生效的配置（调用方持锁）。"""
        audit = (info or {}).get("audit") or {}
        if not audit.get("action"):
            return
        try:
            engine.append_config_audit(
                self._config_path, audit["action"], audit.get("detail"))
        except Exception as exc:  # noqa: BLE001
            info.setdefault("warnings", []).append(
                f"配置已保存，但审计写入失败: {exc}")

    def _employee_op(self, fn):
        """员工管理通用事务：候选副本上跑 engine 原子接口，
        写盘成功才替换内存并落审计，失败内存/磁盘均保持原样。"""
        with self._lock:
            candidate = copy.deepcopy(self.cfg)
            try:
                info = fn(candidate)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            try:
                self._commit_cfg_locked(candidate)
            except Exception as exc:
                return {"ok": False,
                        "error": f"配置保存失败：{exc}。操作未生效，"
                                 "内存与磁盘配置均保持原样。"}
            self._audit_locked(info)
        self._push({"type": "config"})
        return {"ok": True, "info": info}

    def add_employee(self, employee):
        return self._employee_op(
            lambda cfg: engine.add_employee(cfg, employee))

    def update_employee(self, employee_id, patch):
        return self._employee_op(
            lambda cfg: engine.update_employee(cfg, employee_id, patch))

    def delete_employee(self, employee_id):
        return self._employee_op(
            lambda cfg: engine.delete_employee(cfg, employee_id))

    def enable_employee(self, employee_id):
        return self._employee_op(
            lambda cfg: engine.enable_employee(cfg, employee_id))

    def disable_employee(self, employee_id):
        return self._employee_op(
            lambda cfg: engine.disable_employee(cfg, employee_id))

    def update_fallback_queue(self, role, queue):
        return self._employee_op(
            lambda cfg: engine.update_fallback_queue(cfg, role, queue))

    def validate_employee(self, employee):
        problems = engine.validate_employee(employee)
        return {"ok": not problems, "problems": problems}

    def test_employee(self, employee_id, level=3, confirm_quota=False,
                      wait=False):
        """准入五层测试：默认后台跑、结果经 admission 事件推送并
        把 ready 落盘；wait=True 同步返回（测试/脚本用）。"""
        cfg = self._cfg_snapshot()
        emp = engine.get_employee(cfg, employee_id)
        if emp is None:
            return {"ok": False, "error": f"未知员工: {employee_id}"}
        emp = copy.deepcopy(emp)

        def run():
            try:
                result = engine.test_employee(
                    emp, level=level,
                    confirm_quota=bool(confirm_quota))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc),
                        "employeeId": employee_id}
            # ready 结论落盘（员工可能已被删/改：只写 ready 字段，
            # 走同一事务路径；写盘失败如实报，不冒充已保存）
            with self._lock:
                candidate = copy.deepcopy(self.cfg)
                current = engine.get_employee(candidate, employee_id)
                if current is not None:
                    current["ready"] = copy.deepcopy(result["ready"])
                    try:
                        self._commit_cfg_locked(candidate)
                    except Exception as exc:  # noqa: BLE001
                        result = {**result, "ok": False,
                                  "error": f"测试完成但 ready 保存失败: {exc}"}
                    else:
                        self._audit_locked({"audit": {
                            "action": "test_employee",
                            "detail": {
                                "employeeId": employee_id,
                                "level": result.get("level"),
                                "ok": result.get("ok"),
                                "status": result["ready"].get("status"),
                                "refused": result.get("refused"),
                            }}})
            self._push({"type": "admission", "result": result})
            self._push({"type": "config"})
            return {"ok": result.get("ok", False), "result": result}

        if wait:
            return run()
        threading.Thread(target=run, name="admission-test",
                         daemon=True).start()
        return {"ok": True, "pending": True, "employeeId": employee_id,
                "level": level}

    def employee_states(self):
        """登录/额度状态分类（只用已有健康/就绪缓存，不新探活）。"""
        cfg = self._cfg_snapshot()
        with self._lock:
            health = {r.get("id"): r
                      for r in (self._health_cache or [])
                      if isinstance(r, dict)}
            readiness = {r.get("id"): r
                         for r in (self._readiness_cache or [])
                         if isinstance(r, dict)}
        states = []
        for emp in cfg.get("employees") or []:
            try:
                states.append(engine.classify_employee_state(
                    cfg, emp, health=health.get(emp.get("id")),
                    readiness=readiness.get(emp.get("id"))))
            except Exception as exc:  # noqa: BLE001
                states.append({"id": emp.get("id"), "state": "unknown",
                               "detail": str(exc)})
        return {"ok": True, "states": states}

    # ---------- v3.3 绩效统计（只映射 engine，不算第二套口径） ----------
    def employee_performance(self):
        """历史任务绩效总览：engine.employee_performance 的结果原样
        扁平返回（与 team_memory/employee_states 的 ok 包裹风格一致），
        v3.4 新增的 byLevel 按强度分档也随之原样带出，桥接层不重算。
        只报调用次数，不估算 token；引擎缺失/读取失败如实报错。"""
        try:
            result = engine.employee_performance(
                self._cfg_snapshot(), self._config_path)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if not isinstance(result, dict):
            return {"ok": False, "error": "绩效统计数据格式不对"}
        return {"ok": True, **result}

    def list_config_backups(self):
        return {"ok": True,
                "backups": engine.list_config_backups(self._config_path)}

    def restore_config_backup(self, backup=None):
        with self._lock:
            try:
                result = engine.restore_config_backup(
                    self._config_path, backup or None)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            self.cfg = result["cfg"]
        self._push({"type": "config"})
        return {"ok": True, "restoredFrom": result["restoredFrom"],
                "previousBackup": result["previousBackup"]}

    def _quota_view(self, cfg):
        """状态栏额度视图：缓存旧值先行，过期后台刷新。"""
        self._maybe_refresh_quota()
        cache = self._quota_cache
        sup_label = "监工额度"
        exe_label = "执行额度"
        view = {
            "supervisor": {"label": sup_label, "pct": None, "reset": ""},
            "executor": {"label": exe_label, "pct": None, "reset": "无额度接口"},
        }
        if cache and cache["result"].get("ok"):
            groups = cache["result"].get("groups") or []
            bucket = None
            for g in groups:  # 优先 Gemini 组，其次第一组
                buckets = g.get("buckets") or []
                pick = next((b for b in buckets if b.get("window") == "weekly"),
                            buckets[0] if buckets else None)
                if pick and bucket is None:
                    bucket = pick
                if "gemini" in (g.get("name") or "").lower() and pick:
                    bucket = pick
                    break
            if bucket:
                view["supervisor"] = {
                    "label": sup_label,
                    "pct": round(bucket["remainingFraction"] * 100),
                    "reset": ("恢复 " + _fmt_time(bucket.get("resetTime")))
                             if bucket.get("resetTime") else "",
                }
        elif cache and cache["result"].get("error"):
            view["supervisor"]["reset"] = cache["result"]["error"][:60]
        return view

    def _maybe_refresh_quota(self):
        with self._lock:
            fresh = self._quota_cache and \
                time.time() - self._quota_cache["at"] < QUOTA_TTL
            if fresh or self._quota_refreshing:
                return
            self._quota_refreshing = True

        def worker():
            try:
                result = engine.fetch_agy_quota()
            except Exception as exc:
                result = {"ok": False, "groups": [], "error": str(exc)}
            with self._lock:
                self._quota_cache = {"at": time.time(), "result": result}
                self._quota_refreshing = False
            self._push({"type": "quota"})

        threading.Thread(target=worker, name="quota", daemon=True).start()

    def fetch_quota(self):
        self._maybe_refresh_quota()
        with self._lock:
            cache = self._quota_cache
        if not cache:
            return {"ok": False, "pending": True, "groups": [],
                    "error": "正在读取额度…"}
        return cache["result"]

    # ---------- 团队记忆 / 就绪 / 运行中（v2.9） ----------
    def team_memory(self):
        """只读团队记忆总览：memory.memory_overview(memory_root_for(...))。

        memory 模块未落地/接口缺失/读取失败时降级返回空结构+error，
        前端据此显示空态，不崩。
        """
        empty = {"ok": False, "project": [], "task": [], "counts": {}}
        mod = memory
        root_for = getattr(mod, "memory_root_for", None) if mod else None
        overview = getattr(mod, "memory_overview", None) if mod else None
        if not callable(root_for) or not callable(overview):
            return {**empty, "error": "团队记忆模块不可用（memory.py 未就绪）"}
        try:
            result = overview(root_for(self._config_path))
        except Exception as exc:
            return {**empty, "error": f"团队记忆读取失败：{exc}"}
        if not isinstance(result, dict):
            return {**empty, "error": "团队记忆数据格式不对"}
        return {"ok": True,
                "project": result.get("project") or [],
                "task": result.get("task") or [],
                "counts": result.get("counts") or {}}

    def _memory_root(self):
        return memory.memory_root_for(self._config_path)

    def review_memory(self, record_id, action, supersedes=None,
                      reject_reason=None):
        """记忆候选审核：只映射 memory.review_candidate，失败如实报。"""
        if memory is None or not callable(getattr(memory, "review_candidate", None)):
            return {"ok": False, "error": "团队记忆模块不可用"}
        try:
            rec = memory.review_candidate(
                self._memory_root(), str(record_id), str(action),
                actor="boss", supersedes=supersedes or None,
                reject_reason=reject_reason or None)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._push({"type": "memory_changed"})
        return {"ok": True, "record": rec}

    def undo_memory_review(self, record_id):
        """撤销最近一次记忆审核，恢复 candidate；无可撤销如实报错。"""
        if memory is None or not callable(getattr(memory, "undo_review", None)):
            return {"ok": False, "error": "团队记忆模块不可用"}
        try:
            rec = memory.undo_review(self._memory_root(), str(record_id),
                                     actor="boss")
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._push({"type": "memory_changed"})
        return {"ok": True, "record": rec}

    def onboarding_state(self):
        """新手引导状态+安装指引：只映射 onboarding 模块；
        就绪结果用缓存并触发后台刷新（不堵 js_api）。"""
        if onboarding is None:
            return {"ok": False, "error": "新手引导模块不可用",
                    "steps": [], "guides": []}
        readiness = self.employee_readiness()
        cfg = self._cfg_snapshot()
        try:
            state = onboarding.onboarding_state(
                cfg, readiness.get("results") or [],
                cfg.get("settings") or {})
            guides = onboarding.install_guides()
        except Exception as exc:
            return {"ok": False, "error": str(exc), "steps": [], "guides": []}
        return {"ok": True, "pending": bool(readiness.get("pending")),
                "guides": guides, **state}

    def create_sample_task(self, mode="mock"):
        """示例任务：mock 后台跑通不耗额度并标记完成；real 只创建
        不自动运行，返回额度警告等用户确认。"""
        if onboarding is None:
            return {"ok": False, "error": "新手引导模块不可用"}
        mode = str(mode or "mock")
        if mode not in ("mock", "real"):
            return {"ok": False, "error": f"未知示例任务模式: {mode}"}
        cfg = self._cfg_snapshot()
        if mode == "real":
            try:
                result = onboarding.create_sample_task(
                    cfg, self._config_path, mode="real")
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            if result.get("ok"):
                self._push({"type": "tasks_changed"})
            return result

        def worker():
            try:
                result = onboarding.create_sample_task(
                    cfg, self._config_path, mode="mock")
            except Exception as exc:
                result = {"ok": False, "error": str(exc), "mode": "mock"}
            if result.get("ok"):
                with self._lock:
                    try:
                        candidate = copy.deepcopy(self.cfg)
                        candidate["settings"] = onboarding.mark_sample_done(
                            candidate)
                        self._commit_cfg_locked(candidate)
                    except Exception as exc:
                        result = {**result, "ok": False,
                                  "error": f"示例已跑通但标记保存失败：{exc}"
                                           "（内存配置保持原样）"}
            self._push({"type": "sample_done", "result": result})
            self._push({"type": "tasks_changed"})

        threading.Thread(target=worker, name="sample-mock",
                         daemon=True).start()
        return {"ok": True, "pending": True, "mode": "mock",
                "detail": "Mock 示例运行中，不消耗额度"}

    def employee_readiness(self):
        """员工就绪四态（已安装/已登录/headless/完整任务）：异步缓存。

        仿 health_all：立即返回缓存，后台线程跑 engine.employee_readiness
        （探活可能拉起 CLI，不能堵 js_api），完成后推送 readiness 事件。
        engine 还没有该函数时同步返回 ok False+error，前端显示空态。
        """
        fn = getattr(engine, "employee_readiness", None)
        if not callable(fn):
            return {"ok": False, "pending": False, "results": [],
                    "error": "当前引擎不支持员工就绪检查"}
        with self._lock:
            cached = self._readiness_cache
            if self._readiness_refreshing:
                return {"ok": True, "pending": True, "results": cached or []}
            self._readiness_refreshing = True
            cfg = copy.deepcopy(self.cfg)

        def worker():
            error = None
            try:
                results = fn(cfg, engine.tasks_root(cfg, self._config_path))
                if not isinstance(results, list):
                    results, error = [], "就绪检查结果格式不对"
            except Exception as exc:
                results, error = [], str(exc)
            with self._lock:
                self._readiness_cache = results
                self._readiness_refreshing = False
            self._push({"type": "readiness", "results": results,
                        "error": error})

        threading.Thread(target=worker, name="readiness",
                         daemon=True).start()
        return {"ok": True, "pending": True, "results": cached or []}

    def running_tasks(self):
        """正在运行的任务 id 列表：engine.active_task_ids 优先，
        缺失/异常时降级用桥接层自己的运行集合。"""
        fn = getattr(engine, "active_task_ids", None)
        if callable(fn):
            try:
                return [str(t) for t in (fn() or [])]
            except Exception:
                pass
        with self._lock:
            return sorted(self._running)

    # ---------- 关窗确认（有任务在跑时先问） ----------
    def handle_window_closing(self, *args):
        """主窗口 closing 事件：返回 False 取消关闭。

        有任务在跑且未确认过时先取消关闭，另起线程让前端弹自定义
        圆角确认框（window.__confirmCloseRunning）；用户确认后前端回调
        confirm_close 真正销毁窗口，取消则回调 cancel_close_prompt。
        不在 closing 处理器（UI 线程）里直接 evaluate_js 等结果，
        避免 WebView2 回调需要 UI 线程泵消息时死锁。
        """
        with self._lock:
            if self._allow_close:
                return True
            if self._close_prompt_open:
                return False
        running = self.running_tasks()
        if not running:
            return True
        with self._lock:
            if self._close_prompt_open:
                return False
            self._close_prompt_open = True
        threading.Thread(target=self._prompt_close, args=(len(running),),
                         name="close-prompt", daemon=True).start()
        return False

    def _prompt_close(self, count):
        window = self._window
        if window is None:
            self.cancel_close_prompt()
            return
        try:
            kind = window.evaluate_js("typeof window.__confirmCloseRunning")
        except Exception:
            kind = None
        if kind == "function":
            try:
                window.evaluate_js(
                    "window.__confirmCloseRunning(%d)" % int(count))
                return  # 等前端回调 confirm_close / cancel_close_prompt
            except Exception:
                pass
        # 前端确认框不可用（页面未加载完等）：原生确认框兜底
        confirmed = False
        try:
            confirmed = bool(window.create_confirmation_dialog(
                "还有任务在运行",
                f"有 {count} 个任务正在运行。关闭平台会终止员工进程，"
                "已保存的进度保留。确定关闭吗？"))
        except Exception:
            confirmed = False
        self.cancel_close_prompt()
        if confirmed:
            self.confirm_close()

    def confirm_close(self):
        """前端确认关窗：放行 closing 并销毁主窗口。"""
        with self._lock:
            self._allow_close = True
            self._close_prompt_open = False
            window = self._window
        if window is not None:
            def destroy():
                try:
                    window.destroy()
                except Exception:
                    pass
            # 延一拍销毁，让本次 js_api 调用先正常返回给前端
            threading.Timer(0.05, destroy).start()
        return {"ok": True}

    def cancel_close_prompt(self):
        """前端取消关窗：清掉待确认标记，下次点 X 可重新弹框。"""
        with self._lock:
            self._close_prompt_open = False
        return {"ok": True}

    # ---------- 设置 / 数据 ----------
    def load_config(self):
        return self._cfg_snapshot()

    def env_migration_pending(self):
        """旧 env 待手动迁移清单（员工 id+变量名，不含值）。

        配置加载时已把旧 env 值迁出活配置；清单里的变量须由用户
        把值设到系统环境变量后重启平台，标记会自动清除。
        """
        cfg = self._cfg_snapshot()
        return {"ok": True,
                "pending": engine.pending_env_migrations(cfg),
                "report": engine.last_env_migration_report()}

    def save_config(self, patch):
        """合并保存设置面板的修改（v3.3.1 收紧，见模块头规格）。

        只接受 settings/browser/safety 白名单键与 mcpServers 开关；
        employees/connectors/roles 整表与未知顶层键一律拒绝并说明
        应走的接口，不再 merged[key]=value 整表替换绕过员工原子
        接口的完整校验。拒绝时内存/磁盘均不变。
        """
        if not isinstance(patch, dict):
            return {"ok": False, "error": "配置格式不对"}
        with self._lock:
            for key in patch:
                if key in _SAVE_CONFIG_REJECTED:
                    return {"ok": False,
                            "error": _SAVE_CONFIG_REJECTED[key]}
                if key not in _SAVE_CONFIG_SPECS \
                        and key != "mcpServers":
                    return {"ok": False,
                            "error": f"不允许保存的配置段 {key!r}"
                                     "（只许 settings/browser/safety/"
                                     "mcpServers 开关）"}
            for section in _SAVE_CONFIG_SPECS:
                if section in patch:
                    error = _validate_save_config_section(
                        section, patch[section])
                    if error:
                        return {"ok": False, "error": error}
            if "mcpServers" in patch:
                error = _validate_mcp_toggle(
                    self.cfg.get("mcpServers"), patch["mcpServers"])
                if error:
                    return {"ok": False, "error": error}
            merged = copy.deepcopy(self.cfg)
            for section in _SAVE_CONFIG_SPECS:
                if section in patch:
                    merged.setdefault(section, {}).update(
                        copy.deepcopy(patch[section]))
            if "mcpServers" in patch:
                merged["mcpServers"] = copy.deepcopy(
                    patch["mcpServers"])
            try:
                validated = engine.validate_config_dict(merged)
            except Exception as exc:
                return {"ok": False, "error": f"配置校验没通过：{exc}"}
            try:
                self._commit_cfg_locked(validated)
            except Exception as exc:
                return {"ok": False,
                        "error": f"配置保存失败：{exc}。"
                                 "内存与磁盘配置均保持原样。"}
        self._push({"type": "config"})
        return {"ok": True}

    def data_stats(self):
        return engine.data_stats(self._cfg_snapshot(), self._config_path)

    def export_tasks_zip(self, dest=None):
        if not dest:
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            dest = str(engine.base_dir() / f"tasks-export-{stamp}.zip")
        try:
            count = engine.export_tasks_zip(self._cfg_snapshot(), dest,
                                            self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": dest, "count": count}

    def clear_archived(self):
        try:
            n = engine.clear_archived(self._cfg_snapshot(), self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        self._push({"type": "tasks_changed"})
        return {"ok": True, "count": n}

    def reconcile(self):
        cfg = self._cfg_snapshot()
        try:
            engine.reconcile_tasks(cfg, self._config_path)
            engine.recover_tasks(engine.tasks_root(cfg, self._config_path))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}
