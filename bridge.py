"""v2.8.1 网页前端桥接层（pywebview js_api）。

纪律：
- 只映射 engine 现有函数，不写第二套业务逻辑；状态判断/验真都在 engine。
- js_api 方法跑在独立线程：共享状态（cfg/运行集合/额度缓存）一律加锁。
- 长任务（run_task / 额度 / 健康检查）后台线程跑，事件经 evaluate_js 推送，
  不阻塞 js_api 调用；同一任务防重入。
- apply_decision 失败不改状态、原样把 detail 报给前端；成功且需要继续跑的
  动作（approve / switch_employee / retry）才真正启动 run_task。
"""
import copy
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import engine

VERSION = "v2.8.1"
QUOTA_TTL = 60  # 秒；过期才后台刷新，状态栏先显旧值

_GLYPH = {"spinner": "◐", "question": "?", "check": "✓", "dot": "●"}
_LEGACY_THEME = {"porcelain": "macos_light"}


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

    def _save_cfg_locked(self):
        engine.save_config(self.cfg, self._config_path)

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
        }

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
        if st == "failed" and s.get("failureReason"):
            msgs.append({"from": "supervisor", "who": "系统",
                         "time": _fmt_time(s.get("updatedAt")),
                         "text": "失败原因：" + str(s["failureReason"])})
        return msgs

    # ---------- 派活 / 运行 ----------
    def create_task(self, text, adv=None):
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "先一句话说清目标"}
        adv = adv or {}
        with self._lock:
            # 高级配置：员工选择走 swap_role（引擎验真），权限映射 approvalGate
            for role in ("supervisor", "executor", "reviewer"):
                want = adv.get(role)
                if want and want != self._role_employee(self.cfg, role):
                    try:
                        engine.swap_role(self.cfg, role, want)
                    except Exception as exc:
                        return {"ok": False, "error": f"换{role}失败：{exc}"}
            perm = adv.get("permission")
            if perm:
                self.cfg.setdefault("settings", {})["approvalGate"] = \
                    perm in ("高风险先问我", "manual", True)
            self._save_cfg_locked()
            cfg = copy.deepcopy(self.cfg)
        acceptance = ("1. 目标已完成，产物真实存在且可打开\n"
                      "2. 不改动目标范围之外的文件\n"
                      "3. 汇报产物路径与验证结果")
        try:
            status = engine.create_task(cfg, text[:24], text, acceptance,
                                        self._config_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        run = self.run_task(status["id"])
        return {"ok": True, "task_id": status["id"], "run": run}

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
        with self._lock:
            result = engine.apply_decision(d, action_id, self.cfg)
            if result.get("ok"):
                # switch_employee 会改 cfg 的角色映射，落盘保存
                try:
                    self._save_cfg_locked()
                except Exception:
                    pass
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
            try:
                info = engine.swap_role(self.cfg, role, employee_id)
                self._save_cfg_locked()
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": True, "info": info}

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

    # ---------- 设置 / 数据 ----------
    def load_config(self):
        return self._cfg_snapshot()

    def save_config(self, patch):
        """合并保存设置面板的修改（settings/roles/employees/mcpServers 等）。"""
        if not isinstance(patch, dict):
            return {"ok": False, "error": "配置格式不对"}
        with self._lock:
            merged = copy.deepcopy(self.cfg)
            for key, value in patch.items():
                if key in ("settings", "browser", "safety") \
                        and isinstance(value, dict):
                    merged.setdefault(key, {}).update(value)
                elif key == "roles" and isinstance(value, dict):
                    for role, rv in value.items():
                        if isinstance(rv, dict):
                            merged.setdefault("roles", {}).setdefault(role, {}).update(rv)
                elif key in ("employees", "mcpServers", "connectors"):
                    merged[key] = value
            try:
                validated = engine.validate_config_dict(merged)
            except Exception as exc:
                return {"ok": False, "error": f"配置校验没通过：{exc}"}
            self.cfg = validated
            self._save_cfg_locked()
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
