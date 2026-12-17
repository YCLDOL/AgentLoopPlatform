"""AgentLoopPlatform v3.0 切片 B：新手引导后端（纯标准库）。

桥接层后续只做映射，不在这里之外重复引导逻辑：

- ``install_guides()``：已知员工（agy / codebuddy）的安装、登录指引。
  只展示步骤，平台不代装、不保存账号凭证，也不编造下载链接。
- ``onboarding_state(cfg, readiness_results, settings)``：把
  ``engine.employee_readiness`` 的就绪状态串成五步引导，并给出
  overall 进度与下一步。只统计 CLI 型员工：manual 型恒「已安装」、
  API 型不能担任 executor/reviewer，计入会让引导假完成。
- ``create_sample_task(cfg, config_path, mode)``：示例任务。
  mock 模式用 manual/fake 员工配置快照创建任务并立即跑通
  ``engine.run_task`` 全闭环（监工派活 -> 执行产出 hello.txt ->
  审查 PASS -> completed），不调用真实 CLI、不消耗额度，也不修改
  全局 cfg / config 文件；real 模式用当前全局角色配置创建任务，
  带额度警告且不自动运行，等用户确认后由桥接层 ``run_task``。
  因此「示例任务」一步不被真实员工的安装/登录状态挡住：没装
  agy/codebuddy 也能先跑 Mock 演示。
- ``mark_sample_done(cfg)``：返回标记了
  ``settings.onboardingSampleDone`` 的新 settings dict，不写文件、
  不修改传入 cfg；由调用方赋值并落盘。
"""
import copy
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import engine
except ImportError:  # 以非常规方式加载本模块时，按同目录文件兜底
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "agent_loop_engine", Path(__file__).resolve().parent / "engine.py")
    engine = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(engine)

__all__ = [
    "install_guides",
    "onboarding_state",
    "create_sample_task",
    "mark_sample_done",
]

SAMPLE_HELLO_NAME = "hello.txt"
SAMPLE_HELLO_LINE = "Hello, AgentLoopPlatform"

_INSTALL_GUIDES = [
    {
        "employeeId": "agy",
        "name": "反重力 Antigravity (agy CLI)",
        "install": [
            "到 Antigravity 官网下载并安装 Antigravity（agy CLI）；"
            "平台只展示指引，不代为下载或安装。",
            "如官网提供的是桌面应用，请按官网说明同时启用或安装其 CLI "
            "组件，使 agy 命令可用。",
            "安装后重新打开终端，确认 agy 命令已加入 PATH（能被终端找到）。",
        ],
        "login": [
            "在终端运行 agy login，按 CLI 的提示完成登录；"
            "登录凭证由 agy 自己管理，平台不保存账号凭证。",
            "登录后运行下面的验证命令，确认登录状态正常。",
        ],
        "verify": "agy login --status",
        "notes": "默认担任监工与审查。额度可能为账号或家庭组共享，耗尽或"
                 "到期时可在平台顶部一键换人。健康检查使用 "
                 "agy login --status，不要用 agy usage 做探活"
                 "（曾长时间挂起）。不要把账号凭证写进平台配置。",
    },
    {
        "employeeId": "codebuddy",
        "name": "WorkBuddy (CodeBuddy CLI)",
        "install": [
            "到 WorkBuddy / CodeBuddy 官网下载并安装 CodeBuddy CLI；"
            "平台只展示指引，不代为下载或安装。",
            "安装后重新打开终端，确认 codebuddy 命令已加入 PATH"
            "（能被终端找到）。",
        ],
        "login": [
            "按 CodeBuddy 官网或客户端的提示完成登录；"
            "登录凭证由 CodeBuddy 自己管理，平台不保存账号凭证。",
            "登录后运行下面的验证命令，确认 CLI 可用。",
        ],
        "verify": "codebuddy --version",
        "notes": "默认担任执行，提示词经 stdin 管道传入。验证命令只能"
                 "证明 CLI 已安装，登录状态以 CodeBuddy 客户端或实际"
                 "运行结果为准。不要把账号凭证写进平台配置。",
    },
]


def install_guides():
    """返回已知员工的安装/登录指引（深拷贝，调用方改动不污染常量）。

    每项结构：{employeeId, name, install: [步骤], login: [步骤],
    verify: 验证命令, notes}。不含任何下载链接。
    """
    return copy.deepcopy(_INSTALL_GUIDES)


# ---------- 引导状态 ----------

def _readiness_entries(cfg, readiness_results):
    """把 employee_readiness 结果规整成只含 CLI 员工的条目列表。

    manual/API 型、已禁用员工不计入；字段缺失时用 stage 兜底推导，
    loggedIn 缺失且无 stage 依据时保留 None（未知）。
    """
    cfg_employees = {}
    for emp in (cfg or {}).get("employees") or []:
        if isinstance(emp, dict) and emp.get("id"):
            cfg_employees[emp["id"]] = emp
    if isinstance(readiness_results, dict):
        raw = list(readiness_results.values())
    elif isinstance(readiness_results, (list, tuple)):
        raw = list(readiness_results)
    else:
        raw = []
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        emp_id = item.get("id") or item.get("employeeId")
        cfg_emp = cfg_employees.get(emp_id) or {}
        emp_type = item.get("type") or cfg_emp.get("type")
        enabled = item.get("enabled", cfg_emp.get("enabled", True))
        if emp_id == "manual" or emp_type in ("manual", "api"):
            continue
        if enabled is False:
            continue
        stage = item.get("stage")
        installed = item.get("installed")
        if installed is None:
            installed = stage in ("installed", "logged_in",
                                  "headless_ok", "full_task_ok")
        logged_in = item.get("loggedIn")
        if logged_in is None and "loggedIn" not in item:
            if stage in ("logged_in", "headless_ok", "full_task_ok"):
                logged_in = True
            elif stage == "not_installed":
                logged_in = False
        headless = item.get("headlessOk")
        if headless is None:
            headless = stage in ("headless_ok", "full_task_ok")
        entries.append({
            "id": emp_id,
            "name": item.get("name") or cfg_emp.get("name") or emp_id,
            "type": emp_type,
            "installed": bool(installed),
            "loggedIn": logged_in,
            "headlessOk": bool(headless),
            "fullTaskOk": bool(item.get("fullTaskOk")),
        })
    return entries


def _names(entries):
    return "、".join(str(e["name"]) for e in entries)


def onboarding_state(cfg, readiness_results=None, settings=None):
    """把就绪状态串成五步引导，返回 {steps, overall, nextStep, nextStepId}。

    steps 每项 {id, title, state: done|todo|blocked, detail, action}：
    ①至少一个 CLI 员工已安装 ②已登录 ③headless 通过
    ④示例任务跑通（settings.onboardingSampleDone）⑤完成。
    ②③在前置未达成时为 blocked；④因 Mock 演示不依赖真实员工，
    始终可做（todo），不被①②③挡住；⑤在①-④全 done 前为 blocked。
    settings 为 None 时回退 cfg["settings"]；显式传入时以传入为准。
    """
    cfg = cfg or {}
    if settings is None:
        settings = cfg.get("settings") or {}
    sample_done = bool((settings or {}).get("onboardingSampleDone"))

    entries = _readiness_entries(cfg, readiness_results)
    installed = [e for e in entries if e["installed"]]
    logged = [e for e in installed if e["loggedIn"] is True]
    headless = [e for e in logged if e["headlessOk"]]
    login_unknown = [e for e in installed if e["loggedIn"] is None]

    steps = []

    if installed:
        steps.append({
            "id": "install", "title": "安装至少一个员工 CLI",
            "state": "done", "detail": f"已安装：{_names(installed)}",
            "action": None,
        })
    else:
        steps.append({
            "id": "install", "title": "安装至少一个员工 CLI",
            "state": "todo",
            "detail": "尚未检测到已安装的员工 CLI（agy / codebuddy）。",
            "action": "按安装指引安装 agy 或 codebuddy，装好后刷新就绪检测",
        })

    if logged:
        steps.append({
            "id": "login", "title": "登录员工账号", "state": "done",
            "detail": f"已登录：{_names(logged)}", "action": None,
        })
    elif not installed:
        steps.append({
            "id": "login", "title": "登录员工账号", "state": "blocked",
            "detail": "先安装至少一个员工 CLI，再登录。",
            "action": "先完成安装步骤",
        })
    elif login_unknown and len(login_unknown) == len(installed):
        steps.append({
            "id": "login", "title": "登录员工账号", "state": "todo",
            "detail": "已安装，但登录状态未知（尚未做健康检查）。",
            "action": "刷新就绪检测确认登录状态",
        })
    else:
        steps.append({
            "id": "login", "title": "登录员工账号", "state": "todo",
            "detail": f"已安装但尚未确认登录：{_names(installed)}",
            "action": "按指引登录 agy 或 codebuddy 后刷新就绪检测",
        })

    if headless:
        steps.append({
            "id": "headless", "title": "无头（headless）检测通过",
            "state": "done", "detail": f"headless 已通过：{_names(headless)}",
            "action": None,
        })
    elif not logged:
        steps.append({
            "id": "headless", "title": "无头（headless）检测通过",
            "state": "blocked",
            "detail": "先确认员工已登录，再做 headless 检测。",
            "action": "先完成登录步骤",
        })
    else:
        steps.append({
            "id": "headless", "title": "无头（headless）检测通过",
            "state": "todo",
            "detail": "已登录，但 headless 检测尚未通过。",
            "action": "刷新就绪检测；如仍失败，检查 CLI 的无头运行方式"
                      "与登录状态",
        })

    if sample_done:
        steps.append({
            "id": "sample", "title": "跑通示例任务", "state": "done",
            "detail": "示例任务已跑通"
                      "（settings.onboardingSampleDone 已标记）。",
            "action": None,
        })
    else:
        steps.append({
            "id": "sample", "title": "跑通示例任务", "state": "todo",
            "detail": "尚未跑通示例任务。Mock 演示不调用真实 CLI、"
                      "不消耗额度；真实模式会消耗员工额度且不会自动运行。",
            "action": "一键运行 Mock 示例任务，或创建真实示例任务后确认运行",
        })

    complete = all(s["state"] == "done" for s in steps)
    steps.append({
        "id": "complete", "title": "完成新手引导",
        "state": "done" if complete else "blocked",
        "detail": ("新手引导已完成，可以创建真实任务。" if complete
                   else "完成前面步骤后自动完成。"),
        "action": None if complete else "先完成未完成的引导步骤",
    })

    done_count = sum(1 for s in steps if s["state"] == "done")
    total = len(steps)
    next_step = next((dict(s) for s in steps if s["state"] == "todo"), None)
    return {
        "steps": steps,
        "overall": {
            "doneCount": done_count,
            "totalCount": total,
            "percent": round(done_count * 100 / total) if total else 100,
            "complete": complete,
        },
        "nextStep": next_step,
        "nextStepId": next_step["id"] if next_step else None,
    }


def mark_sample_done(cfg):
    """返回标记示例已跑通的新 settings dict，不写文件、不改传入 cfg。

    调用方负责赋值回 cfg["settings"] 并落盘。已有标记时保留原
    onboardingSampleDoneAt，不刷新时间。
    """
    settings = copy.deepcopy((cfg or {}).get("settings") or {})
    if not settings.get("onboardingSampleDone"):
        settings["onboardingSampleDoneAt"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    settings["onboardingSampleDone"] = True
    return settings


# ---------- 示例任务 ----------

# Mock 假员工代码：单行 python -c，跨平台注意 Windows（PowerShell
# 双引号字符串）与 POSIX sh 的共同子集——代码内只用单引号，不出现
# 双引号、$、反引号与花括号（花括号会被 engine 的命令占位符校验
# 误判），dict 一律用 dict(...) 构造。监工从任务配置快照里读出
# 执行员工的 -c 代码并以子进程派活，执行员工产出 hello.txt，
# 审查员工按 engine 的证据规则写 review.json：briefHash/
# acceptanceHash 取 status.json 里建任务时冻结的值（不重算当前
# brief.md/acceptance.md 哈希，与真实 Reviewer 的证据绑定一致）。
# 监工须捕获执行子进程
# 输出再在 PASS 之后打印：engine 只认监工 stdout 首行为 verdict。
_MOCK_EXECUTOR_CODE = (
    "from pathlib import Path; "
    "Path('hello.txt').write_text('Hello, AgentLoopPlatform\\n', "
    "encoding='utf-8'); "
    "print('mock executor wrote hello.txt')"
)
_MOCK_SUPERVISOR_CODE = (
    "import json, subprocess, sys; "
    "from pathlib import Path; "
    "from datetime import datetime, timezone; "
    "att = json.loads(Path('status.json').read_text(encoding='utf-8'))"
    ".get('attemptId') or 'attempt_001'; "
    "now = datetime.now(timezone.utc).isoformat()"
    ".replace('+00:00', 'Z'); "
    "Path('executor').mkdir(exist_ok=True); "
    "Path('executor-prompt.txt').write_text('Mock dispatch: create "
    "hello.txt with a Hello, AgentLoopPlatform line.\\n', "
    "encoding='utf-8'); "
    "Path('executor/dispatch-' + att + '-1.json').write_text("
    "json.dumps(dict(schema=1, type='executor_dispatched', "
    "attemptId=att, seq=1, executorEmployeeId='mock-executor', "
    "briefSummary='Create hello.txt for the onboarding sample', "
    "dispatchedAt=now)), encoding='utf-8'); "
    "cfg = json.loads(Path('task_config_snapshot.json')"
    ".read_text(encoding='utf-8')).get('config') or dict(); "
    "cmd = next(e.get('command') or '' for e in cfg.get('employees') "
    "or [] if e.get('id') == 'mock-executor'); "
    "code = cmd.split(' -c ', 1)[1].strip().strip(chr(34)); "
    "ran = subprocess.run([sys.executable, '-c', code], check=True, "
    "capture_output=True, text=True); "
    "assert Path('hello.txt').is_file() and "
    "'Hello, AgentLoopPlatform' in "
    "Path('hello.txt').read_text(encoding='utf-8'); "
    "Path('executor/report-' + att + '-1.json').write_text("
    "json.dumps(dict(schema=1, type='executor_reported', "
    "attemptId=att, seq=1, status='done', "
    "summary='Mock executor created hello.txt', "
    "claimedArtifacts=[dict(path='hello.txt', "
    "description='Onboarding sample hello file')], "
    "reportedAt=now)), encoding='utf-8'); "
    "print('PASS'); "
    "print('mock supervisor dispatched mock-executor and verified "
    "hello.txt'); "
    "print(ran.stdout.strip())"
)
_MOCK_REVIEWER_CODE = (
    "import hashlib, json; "
    "from pathlib import Path; "
    "from datetime import datetime, timezone; "
    "st = json.loads(Path('status.json').read_text(encoding='utf-8')); "
    "att = st.get('attemptId') or 'attempt_001'; "
    "hello = Path('hello.txt'); "
    "assert hello.is_file() and 'Hello, AgentLoopPlatform' in "
    "hello.read_text(encoding='utf-8'); "
    "brief = st.get('briefHash'); "
    "acc = st.get('acceptanceHash'); "
    "arts = dict(); "
    "arts['hello.txt'] = hashlib.sha256(hello.read_bytes()).hexdigest(); "
    "now = datetime.now(timezone.utc).isoformat()"
    ".replace('+00:00', 'Z'); "
    "Path('review.json').write_text(json.dumps(dict(schema=1, "
    "attemptId=att, verdict='PASS', findings=[], briefHash=brief, "
    "acceptanceHash=acc, artifactHashes=arts, reviewedAt=now)), "
    "encoding='utf-8'); "
    "print('PASS'); "
    "print('mock reviewer verified hello.txt')"
)

_SAMPLE_ACCEPTANCE = (
    "1. 任务目录中存在 hello.txt。\n"
    "2. hello.txt 内容包含 Hello, AgentLoopPlatform。\n"
    "3. 监工结论为 PASS，独立审查结论为 PASS。\n"
)


def _sample_texts(mode):
    if mode == "mock":
        title = "示例任务（Mock 演示）"
        brief = (
            "# 示例任务（Mock 演示）\n\n"
            "这是一个新手引导示例，使用本地 Mock 假员工跑通闭环，"
            "不调用真实 CLI，也不消耗额度。\n\n"
            "监工派活给执行员工，在任务目录创建 hello.txt，内容包含"
            "一行 Hello, AgentLoopPlatform。随后审查员工核对 "
            "hello.txt 并给出结论。\n"
        )
    else:
        title = "示例任务（真实运行）"
        brief = (
            "# 示例任务（真实运行）\n\n"
            "这是一个新手引导示例，使用当前配置的真实员工跑通闭环。\n\n"
            "监工派活给执行员工，只在任务目录内创建 hello.txt，内容"
            "包含一行 Hello, AgentLoopPlatform。随后审查员工核对 "
            "hello.txt 并给出结论。\n"
        )
    return title, brief, _SAMPLE_ACCEPTANCE


def _python_command_prefix():
    """找一个真能跑 -c 的 Python 解释器命令前缀，找不到返回 None。

    脚本运行时 sys.executable 就是解释器；PyInstaller 打包后
    sys.executable 是平台 exe 本身，绝不能拿它跑 -c（会递归启动
    平台），改从 PATH 找 py/python 并实测一遍（避开 Windows 的
    Microsoft Store 占位程序）。
    """
    exe = sys.executable or ""
    if not getattr(sys, "frozen", False) and exe:
        name = Path(exe).name.lower()
        if name.startswith("python") or name in ("py", "py.exe"):
            return f'"{exe}"'
    candidates = (("py", "python", "python3") if engine.IS_WIN
                  else ("python3", "python", "py"))
    for cand in candidates:
        found = shutil.which(cand)
        if not found:
            continue
        argv = [found] + (["-3"] if cand == "py" else []) + ["-c", "print(1)"]
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0 and res.stdout.strip() == "1":
            prefix = f'"{found}"'
            return prefix + " -3" if cand == "py" else prefix
    return None


def _mock_employee(emp_id, name, code, prefix, stdin_file="", notes=""):
    for bad in ('"', "$", "`", "{", "}", "\n"):
        if bad in code:
            raise RuntimeError(f"Mock 员工代码含不安全字符: {bad!r}")
    call = "& " if engine.IS_WIN else ""
    return {
        "id": emp_id, "name": name, "type": "cli", "enabled": True,
        "command": f'{call}{prefix} -c "{code}"',
        "stdinFile": stdin_file, "model": "", "effort": "",
        "healthCheck": f'{call}{prefix} -c "print(1)"',
        "expiryDate": "", "notes": notes,
    }


def _mock_config(cfg, prefix):
    """在 cfg 深拷贝上换成 manual/fake 员工的任务配置快照。

    保留 tasksDir 等 settings，使示例任务落在与真实任务相同的
    tasks 根目录；清掉 MCP/连接器并关审批闸门，Mock 闭环与外部
    环境完全隔离。全局 cfg 不被修改。
    """
    merged = engine.merge_config_defaults(copy.deepcopy(cfg or {}))
    manual = copy.deepcopy(engine.get_employee(merged, "manual") or {})
    manual.update({
        "id": "manual",
        "name": manual.get("name") or "外部规划（Muse / 人工投递派活单）",
        "type": "manual", "enabled": True, "command": "",
        "stdinFile": "", "healthCheck": "",
    })
    note = "新手引导 Mock 假员工：本地 python -c，不调用真实 CLI、不消耗额度。"
    merged["employees"] = [
        manual,
        _mock_employee("mock-supervisor", "Mock 监工（本地假员工）",
                       _MOCK_SUPERVISOR_CODE, prefix, notes=note),
        _mock_employee("mock-executor", "Mock 执行（本地假员工）",
                       _MOCK_EXECUTOR_CODE, prefix,
                       stdin_file="executor-prompt.txt", notes=note),
        _mock_employee("mock-reviewer", "Mock 审查（本地假员工）",
                       _MOCK_REVIEWER_CODE, prefix, notes=note),
    ]
    merged["roles"] = {
        "planner": {"label": "规划", "employeeId": "manual", "fallback": []},
        "supervisor": {"label": "监工", "employeeId": "mock-supervisor",
                       "fallback": []},
        "executor": {"label": "执行", "employeeId": "mock-executor",
                     "fallback": []},
        "reviewer": {"label": "审查", "employeeId": "mock-reviewer",
                     "fallback": []},
    }
    settings = merged.setdefault("settings", {})
    settings.update({
        "approvalGate": False,
        "maxRounds": 1,
        "reviewMaxRounds": 1,
        "taskTimeoutMs": 60000,
        "healthTimeoutMs": 10000,
    })
    merged["mcpServers"] = []
    merged["connectors"] = []
    merged.setdefault("safety", {})["forbidDelete"] = True
    return merged


def _real_config_and_warning(cfg):
    """规整真实模式配置并生成额度警告；配置不可用时返回 (cfg, warning, error)。"""
    merged = engine.merge_config_defaults(copy.deepcopy(cfg or {}))
    roles = merged.get("roles") or {}
    ids = {role: (roles.get(role) or {}).get("employeeId")
           for role in ("supervisor", "executor", "reviewer")}
    warning = (
        "真实模式会调用当前配置的监工/执行/审查员工"
        f"（监工 {ids['supervisor']}、执行 {ids['executor']}、"
        f"审查 {ids['reviewer']}），消耗 agy/CodeBuddy 等员工额度"
        "（自动换人时也可能消耗替补员工额度）。"
        "任务已创建但未自动运行，确认后再运行。"
    )
    errors = []
    for role, emp_id in ids.items():
        emp = engine.get_employee(merged, emp_id) if emp_id else None
        if emp is None:
            errors.append(f"{role} 工位员工不存在: {emp_id}")
            continue
        if role in ("executor", "reviewer"):
            if emp.get("enabled") is False:
                errors.append(f"{role} 工位员工未启用: {emp_id}")
                continue
            try:
                engine.validate_employee_config(emp, role=role)
            except ValueError as exc:
                errors.append(str(exc))
    return merged, warning, "；".join(errors) or None


def create_sample_task(cfg, config_path=None, mode="mock"):
    """创建示例任务，返回 {ok, taskId, mode, warning, status, title,
    taskDir, artifact, error}。

    mode="mock"：用 manual/fake 快照创建并立即跑通 engine.run_task
    闭环，ok 仅在 completed 且 hello.txt 存在时为 True，warning
    为 None；跑通后由调用方用 mark_sample_done 标记。
    mode="real"：用当前全局角色配置创建，warning 说明额度消耗，
    不自动运行（status=idle），等用户确认后由桥接层 run_task。
    mode 非法抛 ValueError；环境/配置问题返回 ok=False 与 error，
    不创建孤儿任务（Mock 运行失败时 taskId 指向已建任务便于排查）。
    """
    if mode not in ("mock", "real"):
        raise ValueError(f"未知示例任务模式: {mode!r}（可选 mock/real）")
    title, brief, acceptance = _sample_texts(mode)
    result = {
        "ok": False, "taskId": None, "mode": mode, "warning": None,
        "status": None, "title": title, "taskDir": None,
        "artifact": SAMPLE_HELLO_NAME, "error": None,
    }

    if mode == "real":
        task_cfg, warning, error = _real_config_and_warning(cfg)
        result["warning"] = warning
        if error:
            result["error"] = error
            return result
    else:
        prefix = _python_command_prefix()
        if prefix is None:
            result["error"] = ("未找到可用的 Python 解释器，Mock 示例"
                               "无法运行；请安装 Python 后重试，或改用"
                               "真实模式。")
            return result
        task_cfg = _mock_config(cfg, prefix)

    try:
        status = engine.create_task(task_cfg, title, brief, acceptance,
                                    config_path)
        result["taskId"] = status["id"]
        result["status"] = status.get("status")
        task_path = engine.task_dir(task_cfg, status["id"], config_path)
        result["taskDir"] = str(task_path)
        if mode == "real":
            result["ok"] = True
            return result
        done = engine.run_task(task_cfg, status["id"], config_path,
                               heartbeat_interval=5)
        result["status"] = done.get("status")
        hello = task_path / SAMPLE_HELLO_NAME
        if done.get("status") == "completed" and hello.is_file():
            result["ok"] = True
        else:
            result["error"] = (
                f"Mock 示例未跑通：status={done.get('status')}，"
                f"hello.txt {'存在' if hello.is_file() else '不存在'}；"
                "请查看任务日志排查。")
        return result
    except Exception as exc:  # noqa: BLE001 - 桥接层需要结构化失败
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
