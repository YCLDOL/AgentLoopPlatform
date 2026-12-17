"""AgentLoopPlatform v3.5 切片2：桌面 Mock E2E（真窗口 + headless-bridge）。

目标链路：启动应用 -> WebView 加载 web-ui/index.html -> 经 JS 调
window.pywebview.api（bridge）创建任务 -> Mock 员工执行生成产物 ->
Reviewer PASS -> 重启应用 -> 任务状态与事件一致。

两种模式：
- 桌面真窗口（默认，本地/桌面跑）：
    python e2e_desktop_mock.py
  父进程在临时目录建隔离 config（Mock 假员工，tasksDir 指向临时
  目录，绝不碰真实 config.json/tasks），再以两个子进程先后启动
  pywebview 真窗口（create 阶段 + verify 阶段，进程级重启，比同
  进程重开窗口更接近真实重启）。create 阶段经 JS 调
  window.pywebview.api.create_task 建任务并运行，轮询 DOM 与
  bridge 状态直到 completed，并用 JS 包装 window.__bridgeEvent
  记录事件推送是否真到达 UI；verify 阶段新进程+新 Bridge+新窗口
  读同一临时目录，经 JS 调 get_state/get_task 并校验 DOM。
  窗口创建后尝试最小化、校验 DOM 前恢复；平台不支持时如实记录
  降级，不假装 hidden。
- headless-bridge（CI windows-latest 可跑，不起窗口）：
    python e2e_desktop_mock.py --headless-bridge
  直接用 Bridge 对象走同一链路：假窗口捕获 _push 的 evaluate_js
  载荷验证事件推送机制，建任务 -> Mock 跑通 -> 新 Bridge 实例
  （模拟重启）恢复校验。不验证 JS/WebView 本身。

环境分层：无 GUI / pywebview 不可用时桌面模式明确报 SKIP 及原因，
绝不假装通过。退出码：0=通过，1=失败，2=SKIP。
AGENT_LOOP_E2E_SKIP_DESKTOP=1 可强制走 SKIP 路径（CI 无桌面时用）。

隔离：config/tasks/memory 全在临时目录；AGENT_LOOP_CONFIG /
AGENT_LOOP_TASKS_DIR / AGENT_LOOP_MEMORY_DIR 三个 env 在运行期间
一律指向临时目录（结束后恢复），堵住任何默认路径泄漏；并对平台
目录真实 config.json 做前后指纹比对作为证据。
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402
import onboarding  # noqa: E402
from bridge import Bridge  # noqa: E402

PLATFORM_DIR = Path(__file__).resolve().parent
FRONTEND = PLATFORM_DIR / "web-ui" / "index.html"
TASK_TEXT = "E2E Mock hello 验证"  # <=24 字，bridge 以全文作标题，DOM 可查
HELLO_LINE = "Hello, AgentLoopPlatform"
REQUIRED_EVENT_TYPES = (
    "task_created", "run_started", "executor_dispatched",
    "executor_reported", "review_started", "review_finished",
    "run_finished",
)
EXIT_PASS, EXIT_FAIL, EXIT_SKIP = 0, 1, 2


# ---------- 结果结构 ----------

class Steps:
    """每步 pass/fail/skip + 证据 detail；任一 fail 则整体失败。"""

    def __init__(self):
        self.items = []

    def add(self, name, ok, detail=""):
        status = "pass" if ok else "fail"
        self.items.append({"name": name, "status": status,
                           "detail": str(detail)})
        return bool(ok)

    def skip(self, name, detail=""):
        self.items.append({"name": name, "status": "skip",
                           "detail": str(detail)})

    @property
    def ok(self):
        return all(s["status"] != "fail" for s in self.items) \
            and any(s["status"] == "pass" for s in self.items)

    def failed_names(self):
        return [s["name"] for s in self.items if s["status"] == "fail"]


def _result(mode, steps, workdir, task_id=None, evidence=None,
            skipped=False, skip_reason=""):
    return {
        "mode": mode,
        "ok": bool(steps.ok and not skipped),
        "skipped": bool(skipped),
        "skip_reason": skip_reason,
        "task_id": task_id,
        "workdir": str(workdir) if workdir else None,
        "steps": steps.items,
        "evidence": evidence or {},
    }


# ---------- 隔离环境 ----------

def _fingerprint(path):
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return {"sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data)}


class IsolatedEnv:
    """临时目录 + 隔离 config（Mock 员工）+ env 重定向。"""

    def __init__(self, workdir=None):
        self.own = workdir is None
        self.root = Path(workdir) if workdir else Path(
            tempfile.mkdtemp(prefix="agentloop-e2e-"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "config.json"
        self.tasks_dir = self.root / "tasks"
        self.memory_dir = self.root / "memory"
        self._saved_env = {}
        self.real_config_before = _fingerprint(
            PLATFORM_DIR / "config.json")

    def __enter__(self):
        for key, value in (
                ("AGENT_LOOP_CONFIG", str(self.config_path)),
                ("AGENT_LOOP_TASKS_DIR", str(self.tasks_dir)),
                ("AGENT_LOOP_MEMORY_DIR", str(self.memory_dir))):
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False

    def write_mock_config(self, steps):
        """用 onboarding 的 Mock 假员工配置作全局角色写隔离 config，
        这样 bridge.create_task（JS 入口）直接走 Mock 闭环。"""
        prefix = onboarding._python_command_prefix()
        if not steps.add("mock_python_prefix", prefix is not None,
                         f"prefix={prefix}"):
            return False
        cfg = onboarding._mock_config({}, prefix)
        cfg["settings"]["tasksDir"] = str(self.tasks_dir)
        self.config_path.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8")
        roles = {r: (cfg["roles"].get(r) or {}).get("employeeId")
                 for r in ("supervisor", "executor", "reviewer")}
        return steps.add(
            "isolated_config_written",
            roles == {"supervisor": "mock-supervisor",
                      "executor": "mock-executor",
                      "reviewer": "mock-reviewer"}
            and (cfg.get("settings") or {}).get("tasksDir") == str(self.tasks_dir),
            f"config={self.config_path} roles={roles} "
            f"tasksDir={self.tasks_dir}")

    def check_real_config_untouched(self, steps):
        after = _fingerprint(PLATFORM_DIR / "config.json")
        return steps.add(
            "real_config_untouched",
            after == self.real_config_before,
            "平台目录 config.json 前后指纹一致"
            if after == self.real_config_before
            else f"真实 config.json 被改动 before={self.real_config_before} "
                 f"after={after}")

    def cleanup(self, keep):
        if self.own and not keep:
            shutil.rmtree(self.root, ignore_errors=True)


def _task_dir(env, task_id):
    return env.tasks_dir / task_id


def _snapshot(bridge, task_id):
    """bridge 视角的任务快照（重启前后可比对的字段）。"""
    state = bridge.get_state()
    entry = next((t for t in state["tasks"] + state["archived_tasks"]
                  if t["id"] == task_id), None)
    detail = bridge.get_task(task_id)
    if entry is None or not detail.get("ok"):
        return None
    return {
        "task_id": task_id,
        "title": entry["name"],
        "status": entry["status"],
        "group": entry["group"],
        "detail_status": detail["status"],
        "events_count": len(detail["events"]),
        "event_types": [e[1] for e in detail["events"]],
        "stations": {k: v["state"]
                     for k, v in detail["stations"].items()},
        "reviewer_desc": detail["stations"]["reviewer"]["desc"],
    }


def _verify_disk(env, task_id, steps, label):
    """磁盘证据：status.json / hello.txt / review.json / events.jsonl。"""
    d = _task_dir(env, task_id)
    evidence = {}
    try:
        status = json.loads((d / "status.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError) as exc:
        steps.add(f"{label}_status_json", False, f"读不到: {exc}")
        return evidence
    evidence["disk_status"] = status.get("status")
    steps.add(f"{label}_status_json",
              status.get("status") == "completed",
              f"status={status.get('status')} title={status.get('title')!r}")
    hello = d / "hello.txt"
    hello_text = hello.read_text(encoding="utf-8") if hello.is_file() else ""
    evidence["hello"] = hello_text.strip()
    steps.add(f"{label}_hello_txt", HELLO_LINE in hello_text,
              f"hello.txt={hello_text.strip()!r}")
    try:
        review = json.loads((d / "review.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        review = {}
    hello_hash = hashlib.sha256(hello.read_bytes()).hexdigest() \
        if hello.is_file() else None
    evidence["review_verdict"] = review.get("verdict")
    steps.add(
        f"{label}_review_pass",
        review.get("verdict") == "PASS"
        and (review.get("artifactHashes") or {}).get("hello.txt")
        == hello_hash
        and review.get("briefHash") == status.get("briefHash")
        and review.get("acceptanceHash") == status.get("acceptanceHash"),
        f"verdict={review.get('verdict')} "
        f"artifactHash一致={((review.get('artifactHashes') or {}).get('hello.txt') == hello_hash)} "
        f"冻结哈希一致={review.get('briefHash') == status.get('briefHash')}")
    events = []
    try:
        for line in (d / "events.jsonl").read_text(
                encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    except (OSError, ValueError) as exc:
        steps.add(f"{label}_events_jsonl", False, f"解析失败: {exc}")
        return evidence
    types = [e.get("type") for e in events]
    evidence["event_types"] = types
    evidence["events_count"] = len(events)
    chain = engine.verify_event_chain(d)
    evidence["event_chain"] = chain
    order_ok = (
        types and types[0] == "task_created"
        and "review_finished" in types and "run_finished" in types
        and types.index("review_finished") < types.index("run_finished"))
    run_finished = next((e for e in events
                         if e.get("type") == "run_finished"), {})
    review_finished = next((e for e in events
                            if e.get("type") == "review_finished"), {})
    steps.add(
        f"{label}_events_jsonl",
        all(t in types for t in REQUIRED_EVENT_TYPES) and order_ok
        and (run_finished.get("data") or {}).get("verdict") == "pass"
        and (review_finished.get("data") or {}).get("verdict") == "PASS"
        and chain.get("valid") is True,
        f"共 {len(events)} 条 types={types} "
        f"哈希链 valid={chain.get('valid')}")
    return evidence


def _wait_completed(bridge, task_id, deadline):
    """轮询 bridge 详情直到终态或超时；返回最后一次详情。"""
    detail = {}
    while time.time() < deadline:
        detail = bridge.get_task(task_id)
        if detail.get("status") in ("completed", "failed", "blocked",
                                    "rejected", "interrupted",
                                    "waiting_approval"):
            return detail
        time.sleep(0.25)
    return detail


# ---------- headless-bridge 模式 ----------

class _FakeWindow:
    """捕获 bridge._push 的 evaluate_js 载荷，验证推送机制本身。"""

    def __init__(self):
        self.payloads = []

    def evaluate_js(self, js):
        marker = "window.__bridgeEvent("
        if marker in js:
            raw = js[js.index(marker) + len(marker):].rstrip(")")
            try:
                self.payloads.append(json.loads(raw))
                return
            except ValueError:
                pass
        self.payloads.append({"raw": js})


def run_headless(timeout=60, keep_temp=False, workdir=None):
    steps = Steps()
    env = IsolatedEnv(workdir)
    evidence = {}
    task_id = None
    deadline = time.time() + timeout
    with env:
        try:
            if not env.write_mock_config(steps):
                return _finish("headless-bridge", steps, env, task_id,
                               evidence, keep_temp)
            bridge = Bridge(config_path=env.config_path)
            rec = bridge.reconcile()
            steps.add("bridge_reconcile", bool(rec.get("ok")), str(rec))
            fake = _FakeWindow()
            bridge.set_window(fake)
            created = bridge.create_task(TASK_TEXT)
            task_id = created.get("task_id")
            steps.add("bridge_create_task",
                      bool(created.get("ok") and task_id),
                      f"create_task -> {created}")
            if not task_id:
                return _finish("headless-bridge", steps, env, task_id,
                               evidence, keep_temp)
            detail = _wait_completed(bridge, task_id, deadline)
            steps.add("task_completed",
                      detail.get("status") == "completed",
                      f"status={detail.get('status')} "
                      f"(超时上限 {timeout}s)")
            pushed = [p.get("type") for p in fake.payloads
                      if p.get("task_id") == task_id]
            evidence["pushed_event_types"] = pushed
            steps.add(
                "bridge_push_events",
                "task_started" in pushed and "task_done" in pushed
                and pushed.index("task_started")
                < pushed.index("task_done"),
                f"假窗口收到推送 {pushed}（headless 只验 bridge 发出，"
                "UI 收到由桌面模式验）")
            snap_before = _snapshot(bridge, task_id)
            steps.add("snapshot_before_restart", snap_before is not None,
                      json.dumps(snap_before, ensure_ascii=False))
            evidence.update(_verify_disk(env, task_id, steps, "disk"))
            # 重启恢复：新 Bridge 实例读同一隔离目录（模拟应用重启）
            bridge2 = Bridge(config_path=env.config_path)
            rec2 = bridge2.reconcile()
            steps.add("restart_reconcile", bool(rec2.get("ok")), str(rec2))
            snap_after = _snapshot(bridge2, task_id)
            evidence["snapshot_before"] = snap_before
            evidence["snapshot_after"] = snap_after
            steps.add(
                "restart_state_consistent",
                snap_after is not None and snap_after == snap_before
                and snap_after["status"] == "completed",
                f"重启前后快照一致={snap_after == snap_before} "
                f"events={None if not snap_after else snap_after['events_count']}")
            evidence.update(_verify_disk(env, task_id, steps,
                                         "disk_after_restart"))
            env.check_real_config_untouched(steps)
        except Exception as exc:  # noqa: BLE001 - E2E 要结构化失败
            steps.add("headless_exception", False,
                      f"{type(exc).__name__}: {exc}")
    return _finish("headless-bridge", steps, env, task_id, evidence,
                   keep_temp)


def _finish(mode, steps, env, task_id, evidence, keep_temp):
    result = _result(mode, steps, env.root, task_id, evidence)
    # 失败保留临时目录供排查；通过且未要求保留则清理
    keep = keep_temp or not result["ok"]
    result["workdir_kept"] = bool(keep and env.own)
    if not keep:
        result["workdir"] = None
    env.cleanup(keep)
    return result


# ---------- 桌面真窗口模式 ----------

def desktop_unavailable_reason():
    """真窗口不可用原因；可用返回 None。不假装能跑。"""
    if os.environ.get("AGENT_LOOP_E2E_SKIP_DESKTOP") == "1":
        return "AGENT_LOOP_E2E_SKIP_DESKTOP=1 强制跳过桌面模式"
    if getattr(sys, "frozen", False):
        return "打包 exe 内无法以子进程方式重跑 E2E 脚本，请用源码跑"
    try:
        import webview  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return f"pywebview 不可用（{type(exc).__name__}: {exc}），" \
               "桌面模式需本地安装 pywebview + 系统 WebView"
    if sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "Linux 无 DISPLAY/WAYLAND_DISPLAY（无 GUI 会话）"
    if sys.platform == "win32":
        # SSH/服务进程在 session 0，无交互桌面：WebView2 窗口会
        # 挂死到超时（2026-12-17 PC SSH 实测子进程 120s 超时），
        # 提前明确 SKIP，请在登录桌面会话里跑。
        try:
            import ctypes
            session_id = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.ProcessIdToSessionId(
                os.getpid(), ctypes.byref(session_id))
            if ok and session_id.value == 0:
                return ("Windows session 0（SSH/服务进程，无交互桌面），"
                        "请在登录桌面会话里跑桌面模式")
        except Exception:
            pass
    if not FRONTEND.is_file():
        return f"前端文件不存在: {FRONTEND}"
    return None


def _js_call(window, expr, deadline, poll=0.25):
    """经 evaluate_js 异步调 JS（Promise 结果存 window.__e2eCall），
    Python 侧轮询取回，不依赖 evaluate_js 对 Promise 的支持。"""
    window.evaluate_js(
        "window.__e2eCall = {done:false};"
        f"Promise.resolve().then(() => ({expr}))"
        ".then(r => { window.__e2eCall = {done:true, result:r}; })"
        ".catch(e => { window.__e2eCall = {done:true, "
        "error:String(e && e.message || e)}; });")
    while time.time() < deadline:
        raw = window.evaluate_js(
            "window.__e2eCall && window.__e2eCall.done"
            " ? JSON.stringify(window.__e2eCall) : ''")
        if raw:
            got = json.loads(raw)
            if got.get("error"):
                raise RuntimeError(f"JS 调用失败: {got['error']}")
            return got.get("result")
        time.sleep(poll)
    raise TimeoutError(f"JS 调用超时: {expr[:80]}")


def _desktop_phase(phase, workdir, result_file, timeout):
    """子进程：起一个真窗口跑 create 或 verify 阶段，结果写 JSON 文件。

    退出码同主脚本。窗口/ WebView 起不来（页面未加载前异常）报
    SKIP(2) 并写明原因；页面加载后链路失败报 FAIL(1)。
    """
    steps = Steps()
    evidence = {"phase": phase}
    env = IsolatedEnv(workdir)
    env.own = False  # 临时目录归父进程管
    task_id = None
    deadline = time.time() + timeout
    outcome = {"exit": EXIT_FAIL}

    def write_result(skipped=False, reason=""):
        result = _result(f"desktop-{phase}", steps, env.root, task_id,
                         evidence, skipped=skipped, skip_reason=reason)
        Path(result_file).write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return result

    with env:
        bridge = Bridge(config_path=env.config_path)
        rec = bridge.reconcile()
        steps.add("bridge_reconcile", bool(rec.get("ok")), str(rec))
        bridge.set_frontend_path(FRONTEND)
        try:
            import webview
        except Exception as exc:  # noqa: BLE001
            write_result(skipped=True,
                         reason=f"pywebview 导入失败: {exc}")
            return EXIT_SKIP
        window = webview.create_window(
            "AgentLoopPlatform E2E", url=str(FRONTEND), js_api=bridge,
            width=1100, height=720, min_size=(900, 600))
        bridge.set_window(window)
        loaded = {"ok": False}

        def worker():
            nonlocal task_id
            try:
                _desktop_worker(phase, env, bridge, window, steps,
                                evidence, deadline,
                                set_task=lambda t: _set_task(t))
                outcome["exit"] = EXIT_PASS if steps.ok else EXIT_FAIL
            except Exception as exc:  # noqa: BLE001
                steps.add("desktop_worker_exception", False,
                          f"{type(exc).__name__}: {exc}")
                outcome["exit"] = EXIT_FAIL
            finally:
                write_result()
                try:
                    window.destroy()
                except Exception:  # noqa: BLE001
                    pass

        def _set_task(t):
            nonlocal task_id
            task_id = t

        def on_loaded():
            if loaded["ok"]:
                return
            loaded["ok"] = True
            steps.add("webview_loaded", True, f"加载 {FRONTEND.name}")
            import threading
            threading.Thread(target=worker, name="e2e-worker",
                             daemon=True).start()

        try:
            window.events.loaded += on_loaded
        except Exception as exc:  # noqa: BLE001
            write_result(skipped=True,
                         reason=f"窗口事件不可用: {exc}")
            return EXIT_SKIP
        try:
            webview.start()
        except Exception as exc:  # noqa: BLE001
            if not loaded["ok"]:
                write_result(
                    skipped=True,
                    reason=f"WebView 启动失败（页面未加载）: "
                           f"{type(exc).__name__}: {exc}")
                return EXIT_SKIP
            steps.add("webview_start_exception", False, str(exc))
            write_result()
            return EXIT_FAIL
    if not Path(result_file).exists():
        # 窗口被关但 worker 没写结果（如启动即失败/被手动关闭）
        write_result(skipped=not loaded["ok"],
                     reason="" if loaded["ok"] else "窗口关闭且页面未加载")
        return EXIT_SKIP if not loaded["ok"] else EXIT_FAIL
    return outcome["exit"]


def _desktop_worker(phase, env, bridge, window, steps, evidence,
                    deadline, set_task):
    # 等 pywebviewready 注入 api（页面 Mock 回退不算数，必须真桥）
    api_ready = False
    while time.time() < deadline:
        try:
            kind = window.evaluate_js(
                "typeof (window.pywebview && window.pywebview.api"
                " && window.pywebview.api.create_task)")
        except Exception:  # noqa: BLE001 - 页面未就绪时 evaluate 可能抛
            kind = None
        if kind == "function":
            api_ready = True
            break
        time.sleep(0.25)
    if not steps.add("js_bridge_ready", api_ready,
                     "window.pywebview.api.create_task 为 function"
                     if api_ready else "超时未等到 pywebview api 注入"):
        return
    # 尝试最小化（hidden 在 WebView2 上可能节流 JS 定时器，故不用）；
    # 不支持就如实记录降级为可见窗口继续跑。
    try:
        window.minimize()
        evidence["window_mode"] = "minimized（DOM 校验前恢复）"
    except Exception as exc:  # noqa: BLE001
        evidence["window_mode"] = f"visible（最小化不支持: {exc}）"
    steps.add("window_mode", True, evidence["window_mode"])

    if phase == "create":
        # 包装 __bridgeEvent 记录推送是否真到达 UI（链式调用原处理）
        window.evaluate_js(
            "window.__e2ePushes = [];"
            "window.__e2eOrigBridgeEvent = window.__bridgeEvent;"
            "window.__bridgeEvent = (ev) => {"
            "  window.__e2ePushes.push(ev);"
            "  if (window.__e2eOrigBridgeEvent)"
            "    window.__e2eOrigBridgeEvent(ev); };")
        created = _js_call(
            window,
            f"window.pywebview.api.create_task("
            f"{json.dumps(TASK_TEXT, ensure_ascii=False)}, null)",
            deadline)
        task_id = (created or {}).get("task_id")
        set_task(task_id)
        evidence["js_create_result"] = created
        if not steps.add("js_create_task",
                         bool(created and created.get("ok") and task_id),
                         f"JS -> bridge.create_task 返回 {created}"):
            return
        detail = _wait_completed(bridge, task_id, deadline)
        steps.add("task_completed", detail.get("status") == "completed",
                  f"bridge 详情 status={detail.get('status')}")
        # JS 侧再查一遍状态（JS -> bridge -> engine 读路径）
        js_state = _js_call(window, "window.pywebview.api.get_state()",
                            deadline)
        entry = next((t for t in (js_state or {}).get("tasks", [])
                      if t.get("id") == task_id), None)
        steps.add("js_get_state_completed",
                  bool(entry and entry.get("status") == "completed"),
                  f"JS get_state 中任务条目={entry}")
        pushes = json.loads(window.evaluate_js(
            "JSON.stringify(window.__e2ePushes || [])") or "[]")
        pushed = [p.get("type") for p in pushes
                  if p.get("task_id") == task_id]
        evidence["ui_pushed_event_types"] = pushed
        steps.add("ui_received_push_events",
                  "task_started" in pushed and "task_done" in pushed,
                  f"UI __bridgeEvent 收到 {pushed}")
    else:  # verify：重启后的新窗口，经 JS 读回任务
        expected = json.loads((env.root / "expected.json").read_text(
            encoding="utf-8"))
        task_id = expected["task_id"]
        set_task(task_id)
        js_state = _js_call(window, "window.pywebview.api.get_state()",
                            deadline)
        entry = next((t for t in (js_state or {}).get("tasks", [])
                      if t.get("id") == task_id), None)
        steps.add("js_restart_get_state",
                  bool(entry and entry.get("status") == "completed"
                       and entry.get("name") == expected["title"]),
                  f"重启后 JS get_state 条目={entry}")
        js_task = _js_call(
            window,
            "window.pywebview.api.get_task("
            f"{json.dumps(task_id, ensure_ascii=False)})",
            deadline)
        steps.add(
            "js_restart_get_task",
            bool(js_task and js_task.get("ok")
                 and js_task.get("status") == "completed"
                 and len(js_task.get("events") or [])
                 == expected["events_count"]),
            f"重启后 JS get_task status="
            f"{(js_task or {}).get('status')} events="
            f"{len((js_task or {}).get('events') or [])}"
            f"（期望 {expected['events_count']}）")
        evidence["expected"] = expected

    # DOM 校验：恢复窗口后轮询页面文本出现任务标题 + 已完成。
    # 页面自身有 5 秒轮询刷新 + __bridgeEvent 推送刷新；先被动等，
    # 超时再显式 refresh() 并如实标注，不把手动刷新冒充推送效果。
    try:
        window.restore()
    except Exception:  # noqa: BLE001
        try:
            window.show()
        except Exception:  # noqa: BLE001
            pass
    dom_ok, dom_how = _wait_dom(window, min(deadline, time.time() + 15))
    if not dom_ok and time.time() < deadline:
        try:
            window.evaluate_js("typeof refresh === 'function' && refresh()")
        except Exception:  # noqa: BLE001
            pass
        dom_ok, _ = _wait_dom(window, min(deadline, time.time() + 10))
        dom_how = "被动刷新未出现，显式 refresh() 后出现" if dom_ok \
            else "refresh() 后仍未出现"
    steps.add("dom_shows_completed_task", dom_ok,
              f"DOM 含标题 {TASK_TEXT!r} 与「已完成」；{dom_how}")
    snap = _snapshot(bridge, task_id)
    evidence["snapshot"] = snap
    steps.add("bridge_snapshot", snap is not None
              and snap["status"] == "completed",
              json.dumps(snap, ensure_ascii=False))


def _wait_dom(window, deadline):
    while time.time() < deadline:
        try:
            text = window.evaluate_js(
                "document.body ? document.body.innerText : ''") or ""
        except Exception:  # noqa: BLE001
            text = ""
        if TASK_TEXT in text and "已完成" in text:
            return True, "推送/轮询刷新后被动出现"
        time.sleep(0.5)
    return False, "时限内未出现"


def run_desktop(timeout=180, keep_temp=False, workdir=None):
    steps = Steps()
    reason = desktop_unavailable_reason()
    if reason:
        steps.skip("desktop_window", reason)
        return _result("desktop", steps, workdir, skipped=True,
                       skip_reason=reason)
    env = IsolatedEnv(workdir)
    evidence = {}
    task_id = None
    with env:
        try:
            if not env.write_mock_config(steps):
                return _finish("desktop", steps, env, task_id, evidence,
                               keep_temp)
            phase_timeout = max(30, timeout // 2)
            snap_before = None
            for phase in ("create", "verify"):
                if phase == "verify":
                    (env.root / "expected.json").write_text(json.dumps({
                        "task_id": task_id,
                        "title": snap_before["title"],
                        "events_count": snap_before["events_count"],
                    }, ensure_ascii=False), encoding="utf-8")
                result_file = env.root / f"phase-{phase}.json"
                cmd = [sys.executable, str(Path(__file__).resolve()),
                       "--desktop-phase", phase,
                       "--workdir", str(env.root),
                       "--result-file", str(result_file),
                       "--timeout", str(phase_timeout)]
                try:
                    proc = subprocess.run(
                        cmd, capture_output=True, text=True,
                        timeout=phase_timeout + 30)
                    rc, tail = proc.returncode, (proc.stderr or "")[-500:]
                except subprocess.TimeoutExpired:
                    steps.add(f"desktop_{phase}_process", False,
                              f"子进程超时（>{phase_timeout + 30}s）已杀")
                    break
                if not result_file.is_file():
                    steps.add(f"desktop_{phase}_process", False,
                              f"子进程 rc={rc} 且无结果文件 stderr={tail}")
                    break
                phase_result = json.loads(result_file.read_text(
                    encoding="utf-8"))
                for s in phase_result["steps"]:
                    steps.items.append(
                        {**s, "name": f"{phase}:{s['name']}"})
                evidence[f"phase_{phase}"] = phase_result["evidence"]
                if phase_result.get("skipped"):
                    steps.skip(f"desktop_{phase}",
                               phase_result.get("skip_reason", ""))
                    return _finish_skip(env, steps, evidence,
                                        phase_result.get("skip_reason", ""),
                                        keep_temp)
                if phase == "create":
                    task_id = phase_result.get("task_id")
                    snap_before = phase_result["evidence"].get("snapshot")
                    if not task_id or not snap_before:
                        steps.add("desktop_create_snapshot", False,
                                  "create 阶段没拿到 task_id/快照")
                        break
                    evidence.update(_verify_disk(env, task_id, steps,
                                                 "disk"))
                else:
                    snap_after = phase_result["evidence"].get("snapshot")
                    evidence["snapshot_before"] = snap_before
                    evidence["snapshot_after"] = snap_after
                    steps.add(
                        "restart_state_consistent",
                        snap_after is not None
                        and snap_after == snap_before,
                        f"重启（新进程+新窗口）前后快照一致="
                        f"{snap_after == snap_before}")
                    evidence.update(_verify_disk(
                        env, task_id, steps, "disk_after_restart"))
            env.check_real_config_untouched(steps)
        except Exception as exc:  # noqa: BLE001
            steps.add("desktop_exception", False,
                      f"{type(exc).__name__}: {exc}")
    return _finish("desktop", steps, env, task_id, evidence, keep_temp)


def _finish_skip(env, steps, evidence, reason, keep_temp):
    result = _result("desktop", steps, env.root, evidence=evidence,
                     skipped=True, skip_reason=reason)
    keep = keep_temp
    result["workdir_kept"] = bool(keep and env.own)
    if not keep:
        result["workdir"] = None
    env.cleanup(keep)
    return result


# ---------- CLI ----------

def _print_human(result):
    if result["skipped"]:
        print(f"SKIP [{result['mode']}] {result['skip_reason']}")
    for s in result["steps"]:
        mark = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[s["status"]]
        print(f"{mark} {s['name']}" + (f" — {s['detail']}"
                                       if s["detail"] else ""))
    passed = sum(1 for s in result["steps"] if s["status"] == "pass")
    print(f"\n[{result['mode']}] {passed}/{len(result['steps'])} 步通过"
          f"，task_id={result['task_id']}"
          + (f"，临时目录保留: {result['workdir']}"
             if result.get("workdir_kept") else ""))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="AgentLoopPlatform 桌面 Mock E2E")
    parser.add_argument("--headless-bridge", action="store_true",
                        help="不起窗口，用 Bridge 对象走同一链路（CI 可跑）")
    parser.add_argument("--timeout", type=int, default=None,
                        help="超时上限秒（headless 默认 60，桌面默认 180）")
    parser.add_argument("--keep-temp", action="store_true",
                        help="保留临时目录（失败时默认保留）")
    parser.add_argument("--json", action="store_true",
                        help="只输出结构化 JSON 结果")
    parser.add_argument("--workdir", default=None,
                        help="指定工作目录（默认新建临时目录）")
    parser.add_argument("--desktop-phase", choices=("create", "verify"),
                        default=None, help=argparse.SUPPRESS)
    parser.add_argument("--result-file", default=None,
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.desktop_phase:
        return _desktop_phase(args.desktop_phase, args.workdir,
                              args.result_file, args.timeout or 90)
    if args.headless_bridge:
        result = run_headless(timeout=args.timeout or 60,
                              keep_temp=args.keep_temp,
                              workdir=args.workdir)
    else:
        result = run_desktop(timeout=args.timeout or 180,
                             keep_temp=args.keep_temp,
                             workdir=args.workdir)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    if result["skipped"]:
        return EXIT_SKIP
    return EXIT_PASS if result["ok"] else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
