"""v3.5 切片1 执行者替补自测（executor fallback）。

覆盖：额度故障换替补成功跑通、登录过期换替补（且不误换监工）、
无合格替补 BLOCKED（blockCause=executor_unavailable + Needs You
条目 + 换执行员工决策）、验收 FAIL / Reviewer FAIL 不换人、
API/manual/停用/不存在替补跳过并 log、开跑前执行者停用/API
直接替补、开跑前无合格执行者 BLOCKED、派活无报告+监工超时
换人、队列耗尽每人只试一次、同人兼岗 independenceWarning、
swap 记录与 executor_swapped 事件齐全、监工提示词含员工故障
上报要求。假员工不耗任何额度，临时目录隔离。

运行：python test_executor_fallback_v35.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

PY = sys.executable
CALL = "& " if engine.IS_WIN else ""
PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def fake_employee(tmp, emp_id, body, **extra):
    script = Path(tmp) / f"{emp_id}.py"
    script.write_text(body, encoding="utf-8")
    emp = {
        "id": emp_id, "name": emp_id, "type": "cli", "enabled": True,
        "command": f'{CALL}"{PY}" "{script}" {{prompt}}', "stdinFile": "",
        "model": "", "effort": "", "healthCheck": f'{CALL}"{PY}" -c "print(1)"',
        "expiryDate": "", "notes": "",
    }
    emp.update(extra)
    return emp


# 假监工：从提示词里解析当前执行者 id 与 attemptId，按 behavior
# 表写 dispatch/report JSON。behavior[exec_id] 可含 report_status
# (done/failed)、summary、verdict（首行 PASS/FAIL/None）、exit、
# stdout_extra、dispatch_only（只写 dispatch 然后睡，模拟执行者
# 挂死拖到监工超时）。未列出的执行者默认 done + PASS。
def sup_body(behavior=None):
    return (
        "import json, os, re, sys, time\n"
        "from pathlib import Path\n"
        f"BEHAVIOR = {behavior or {}!r}\n"
        "prompt = os.environ.get('AGENT_LOOP_PROMPT', '')\n"
        "m = re.search(r'Executor employee: .*?\\(([^)]+)\\)', prompt)\n"
        "exec_id = m.group(1) if m else 'unknown'\n"
        "m2 = re.search(r'current attemptId: ([^)]+)\\)', prompt)\n"
        "att = m2.group(1) if m2 else 'attempt_001'\n"
        "b = BEHAVIOR.get(exec_id, {})\n"
        "ex = Path('executor')\n"
        "ex.mkdir(exist_ok=True)\n"
        "dispatch = {'schema': 1, 'type': 'executor_dispatched',"
        " 'attemptId': att, 'seq': 1, 'executorEmployeeId': exec_id,"
        " 'briefSummary': 'write output.txt',"
        " 'dispatchedAt': '2026-12-17T00:00:00Z'}\n"
        "(ex / f'dispatch-{att}-1.json').write_text("
        "json.dumps(dispatch), encoding='utf-8')\n"
        "if b.get('dispatch_only'):\n"
        "    time.sleep(b.get('sleep', 30))\n"
        "report_status = b.get('report_status', 'done')\n"
        "if report_status == 'done':\n"
        "    Path('output.txt').write_text('done by ' + exec_id,"
        " encoding='utf-8')\n"
        "    claimed = [{'path': 'output.txt', 'description': 'out'}]\n"
        "else:\n"
        "    claimed = []\n"
        "report = {'schema': 1, 'type': 'executor_reported',"
        " 'attemptId': att, 'seq': 1, 'status': report_status,"
        " 'summary': b.get('summary', 'ok'),"
        " 'claimedArtifacts': claimed,"
        " 'reportedAt': '2026-12-17T00:01:00Z'}\n"
        "(ex / f'report-{att}-1.json').write_text("
        "json.dumps(report), encoding='utf-8')\n"
        "verdict = b.get('verdict', 'PASS')\n"
        "if verdict:\n"
        "    print(verdict)\n"
        "if b.get('stdout_extra'):\n"
        "    print(b['stdout_extra'])\n"
        "sys.exit(b.get('exit', 0))\n"
    )


# 假 Reviewer 必须写全证据字段（attemptId/briefHash/acceptanceHash/
# artifactHashes），同 test_engine.py 的 FAKE_REVIEW_FIELDS 口径。
FAKE_REVIEW_FIELDS = (
    "import hashlib as _hl, json as _json\n"
    "from pathlib import Path as _P\n"
    "_att = 'attempt_001'\n"
    "try:\n"
    "    _att = _json.loads(_P('status.json').read_text(encoding='utf-8')).get('attemptId') or _att\n"
    "except Exception:\n"
    "    pass\n"
    "_acc = _hl.sha256(_P('acceptance.md').read_bytes()).hexdigest() if _P('acceptance.md').exists() else _hl.sha256(b'').hexdigest()\n"
    "_brief = _hl.sha256(_P('brief.md').read_bytes()).hexdigest() if _P('brief.md').exists() else _hl.sha256(b'').hexdigest()\n"
    "_arts = {}\n"
    "for _rp in (sorted(_P('executor').glob('report-*.json')) if _P('executor').is_dir() else []):\n"
    "    try:\n"
    "        _rep = _json.loads(_rp.read_text(encoding='utf-8'))\n"
    "    except Exception:\n"
    "        continue\n"
    "    if _rep.get('attemptId') != _att:\n"
    "        continue\n"
    "    for _it in _rep.get('claimedArtifacts') or []:\n"
    "        _path = _it.get('path') if isinstance(_it, dict) else _it\n"
    "        if _path and _P(_path).is_file():\n"
    "            _arts[str(_path)] = _hl.sha256(_P(_path).read_bytes()).hexdigest()\n"
)


def fake_review_body(verdict="PASS", findings="[]"):
    return (
        FAKE_REVIEW_FIELDS
        + "import json\nfrom pathlib import Path\n"
        + "Path('review.json').write_text(json.dumps({"
        + "'schema': 1, 'attemptId': _att, 'verdict': '" + verdict + "', "
        + "'findings': " + findings + ", 'briefHash': _brief, "
        + "'acceptanceHash': _acc, 'artifactHashes': _arts}), "
        + "encoding='utf-8')\n"
        + "print('" + verdict + "')\n"
    )


def api_employee(emp_id="exec-api"):
    return {"id": emp_id, "name": emp_id, "type": "api", "enabled": True,
            "command": "", "stdinFile": "", "model": "m", "effort": "",
            "healthCheck": "", "expiryDate": "", "notes": "",
            "baseUrl": "https://example.invalid/v1",
            "apiKeyEnv": "FAKE_API_KEY_V35"}


def manual_employee(emp_id="manual-1"):
    return {"id": emp_id, "name": emp_id, "type": "manual",
            "enabled": True, "command": "", "stdinFile": "", "model": "",
            "effort": "", "healthCheck": "", "expiryDate": "", "notes": ""}


def make_cfg(tmp, employees, supervisor, sup_fallback, executor,
             exec_fallback, reviewer="rev-fake", task_timeout_ms=30000):
    cfg = {
        "version": 1,
        "settings": {"healthTimeoutMs": 10000, "maxRounds": 2,
                     "taskTimeoutMs": task_timeout_ms, "tasksDir": "tasks"},
        "employees": employees,
        "roles": {
            "planner": {"label": "规划", "employeeId": "manual-1",
                        "fallback": []},
            "supervisor": {"label": "监工", "employeeId": supervisor,
                           "fallback": sup_fallback},
            "executor": {"label": "执行", "employeeId": executor,
                         "fallback": exec_fallback},
            "reviewer": {"label": "审查", "employeeId": reviewer,
                         "fallback": []},
        },
    }
    path = Path(tmp) / "config.json"
    engine.save_config(cfg, path)
    return engine.load_config(path), path


def base_employees(tmp, sup_behavior=None, reviewer_verdict="PASS"):
    return [
        manual_employee(),
        fake_employee(tmp, "exec-a", "print('exec a ran')\n"),
        fake_employee(tmp, "exec-b", "print('exec b ran')\n"),
        fake_employee(tmp, "exec-c", "print('exec c ran')\n"),
        fake_employee(tmp, "exec-off", "print('exec off ran')\n",
                      enabled=False),
        api_employee(),
        fake_employee(tmp, "sup-main", sup_body(sup_behavior)),
        fake_employee(tmp, "sup-backup", sup_body()),
        fake_employee(tmp, "rev-fake", fake_review_body(reviewer_verdict)),
    ]


def run_scenario(tmp, name, sup_behavior=None, supervisor="sup-main",
                 sup_fallback=(), executor="exec-a", exec_fallback=(),
                 reviewer="rev-fake", reviewer_verdict="PASS",
                 task_timeout_ms=30000, extra_employees=(), mutate=None):
    root = Path(tmp) / name
    root.mkdir(parents=True)
    employees = base_employees(root, sup_behavior, reviewer_verdict)
    employees.extend(extra_employees(root) if callable(extra_employees)
                     else extra_employees)
    cfg, path = make_cfg(root, employees, supervisor, list(sup_fallback),
                         executor, list(exec_fallback), reviewer=reviewer,
                         task_timeout_ms=task_timeout_ms)
    if mutate:
        mutate(cfg)
    task = engine.create_task(
        cfg, name, "write output.txt with a greeting",
        "output.txt exists and is not empty", path)
    done = engine.run_task(cfg, task["id"], path, heartbeat_interval=0)
    task_dir = engine.task_dir(cfg, task["id"], path)
    events = engine.read_events(task_dir, limit=None)
    log_text = (task_dir / "log.txt").read_text(encoding="utf-8")
    return cfg, path, task, task_dir, done, events, log_text


def swaps_of(done, role=None):
    return [s for s in done.get("swaps") or []
            if role is None or s.get("role") == role]


def test_units():
    cfg = {
        "employees": [
            {"id": "e-cli", "type": "cli", "enabled": True,
             "command": "x {prompt}"},
            {"id": "e-off", "type": "cli", "enabled": False,
             "command": "x {prompt}"},
            {"id": "e-api", "type": "api", "enabled": True,
             "baseUrl": "https://example.invalid/v1"},
            {"id": "e-manual", "type": "manual", "enabled": True},
            {"id": "e-nocmd", "type": "cli", "enabled": True,
             "command": ""},
        ],
        "roles": {
            "supervisor": {"employeeId": "sup-1", "fallback": []},
            "executor": {"employeeId": "e-cli",
                         "fallback": ["e-api", "e-cli", "e-off"]},
            "reviewer": {"employeeId": "rev-1", "fallback": []},
        },
    }
    check("候选队列 = 主员工 + fallback 且去重",
          engine._executor_candidate_ids(cfg)
          == ["e-cli", "e-api", "e-off"])
    check("合格 CLI 执行者无问题",
          engine._executor_qualification_problem(cfg, "e-cli") is None)
    check("不存在/停用/API/manual/无 command 均不合格",
          all(engine._executor_qualification_problem(cfg, cid)
              for cid in ("ghost", "e-off", "e-api", "e-manual",
                          "e-nocmd")))
    logs = []
    idx, emp = engine._next_qualified_executor(
        cfg, ["e-api", "e-off", "e-cli"], 0, log=logs.append)
    check("跳过不合格候选选首个合格并逐个 log",
          idx == 2 and emp["id"] == "e-cli" and len(logs) == 2
          and "e-api" in logs[0] and "e-off" in logs[1])
    idx, emp = engine._next_qualified_executor(cfg, ["e-api"], 0)
    check("队列耗尽返回 None 不循环", idx is None and emp is None)

    def ev(kind, att="attempt_001", **data):
        return {"type": kind, "attempt_id": att,
                "data": {"attemptId": att, **data}}

    fault = engine._executor_fault_from_events(
        [ev("executor_dispatched"),
         ev("executor_reported", status="failed",
            summary="quota exceeded, 429 too many requests")],
        "attempt_001")
    check("report failed + 额度 summary 判执行者故障",
          fault and fault["kind"] == "auth_quota")
    check("report failed 但产物质量问题不判故障",
          engine._executor_fault_from_events(
              [ev("executor_dispatched"),
               ev("executor_reported", status="failed",
                  summary="criterion 2 not met: output incomplete")],
              "attempt_001") is None)
    check("派活无报告 + 监工超时判疑似挂死",
          (engine._executor_fault_from_events(
              [ev("executor_dispatched")], "attempt_001",
              timed_out=True) or {}).get("kind") == "timeout_no_report")
    check("派活无报告但监工未超时不判故障",
          engine._executor_fault_from_events(
              [ev("executor_dispatched")], "attempt_001") is None)
    check("有报告时超时不按挂死判（证据不明确）",
          engine._executor_fault_from_events(
              [ev("executor_dispatched"),
               ev("executor_reported", status="done", summary="ok")],
              "attempt_001", timed_out=True) is None)
    check("其它 attempt 的故障事件不串扰本 attempt",
          engine._executor_fault_from_events(
              [ev("executor_reported", att="attempt_009",
                  status="failed", summary="login expired")],
              "attempt_001") is None)

    check("与监工同人给 independence 警告",
          "supervisor" in (engine._executor_independence_warning(
              cfg, "sup-1") or ""))
    check("与 Reviewer 同人给 independence 警告",
          "reviewer" in (engine._executor_independence_warning(
              cfg, "rev-1") or ""))
    check("不同人无 independence 警告",
          engine._executor_independence_warning(cfg, "e-cli") is None)

    prompt = engine.build_supervisor_prompt(
        "/tmp/task-v35",
        {"id": "e-cli", "name": "e-cli", "command": "x {prompt}"}, 2,
        engine.merge_config_defaults({}))
    check("监工提示词含员工故障上报要求（failed+原始错误+不顶替+不写 FAIL）",
          'status "failed"' in prompt
          and "ORIGINAL error" in prompt
          and "do NOT do the executor's work yourself" in prompt
          and "acceptance FAIL" in prompt)

    # swap_role 同人兼岗 warnings 不回归（v3.1 既有逻辑）
    cfg2 = {
        "employees": [
            {"id": "dual", "type": "cli", "enabled": True,
             "command": "x {prompt}"},
            {"id": "e-off", "type": "cli", "enabled": False,
             "command": "x {prompt}"},
        ],
        "roles": {
            "supervisor": {"employeeId": "dual", "fallback": []},
            "executor": {"employeeId": "e-off", "fallback": []},
            "reviewer": {"employeeId": "dual", "fallback": []},
        },
    }
    info = engine.swap_role(cfg2, "executor", "dual")
    check("swap_role 同人兼岗 warnings 不回归",
          bool(info["warnings"]) and "兼岗" in info["warnings"][0])
    try:
        engine.swap_role(cfg2, "executor", "e-off")
        disabled_rejected = False
    except ValueError:
        disabled_rejected = True
    check("swap_role 拒绝停用员工不回归", disabled_rejected)


def test_quota_swap(tmp):
    behavior = {"exec-a": {
        "report_status": "failed",
        "summary": "quota exceeded: 429 too many requests",
        "verdict": "FAIL",
        "stdout_extra": "executor quota exceeded",
    }}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "quota-swap", sup_behavior=behavior,
        exec_fallback=["exec-b"])
    check("额度故障换替补后跑通 completed",
          done["status"] == "completed")
    sw = swaps_of(done, "executor")
    check("swap 记录齐全（at/role/from/to/reason 含原始错误）",
          len(sw) == 1 and sw[0]["from"] == "exec-a"
          and sw[0]["to"] == "exec-b" and bool(sw[0].get("at"))
          and "quota exceeded" in sw[0]["reason"])
    check("验收 FAIL + 执行者故障证据时不终态 FAIL、优先换执行者",
          len(done["attempts"]) == 2
          and [a["executor"] for a in done["attempts"]]
          == ["exec-a", "exec-b"]
          and done["executorEmployeeId"] == "exec-b")
    swapped = [e for e in events if e["type"] == "executor_swapped"]
    check("executor_swapped 事件齐全",
          len(swapped) == 1
          and swapped[0]["data"]["from"] == "exec-a"
          and swapped[0]["data"]["to"] == "exec-b"
          and swapped[0]["attempt_id"] == "attempt_001")
    check("新 attempt 用新执行者命令重跑（prompt + dispatch 文件）",
          "exec-b" in (task_dir / "supervisor-prompt.txt").read_text(
              encoding="utf-8")
          and (task_dir / "executor"
               / "dispatch-attempt_002-1.json").is_file()
          and (task_dir / "executor"
               / "report-attempt_002-1.json").is_file())
    check("日志含自动换执行者", "自动换人: 执行者 exec-a -> exec-b"
          in log_text)


def test_login_swap_no_sup_swap(tmp):
    behavior = {"exec-a": {
        "report_status": "failed",
        "summary": "login expired, please sign in again (401)",
        "verdict": None,
        "stdout_extra": "Authentication required",
        "exit": 1,
    }}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "login-swap", sup_behavior=behavior,
        sup_fallback=["sup-backup"], exec_fallback=["exec-b"])
    check("登录过期换执行者替补后跑通", done["status"] == "completed")
    check("执行者故障优先于监工换人（不误换监工、同一监工重跑）",
          swaps_of(done, "supervisor") == []
          and len(swaps_of(done, "executor")) == 1
          and [a["supervisor"] for a in done["attempts"]]
          == ["sup-main", "sup-main"])


def test_no_fallback_blocked(tmp):
    behavior = {"exec-a": {
        "report_status": "failed",
        "summary": "quota exceeded: balance insufficient",
        "verdict": "FAIL",
    }}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "no-fallback-blocked", sup_behavior=behavior,
        exec_fallback=[])
    check("无合格替补转 BLOCKED（不假装完成、不静默 failed）",
          done["status"] == "blocked"
          and done.get("blockCause") == "executor_unavailable"
          and done.get("failureKind") == "external_unavailable"
          and "quota exceeded" in (done.get("failureReason") or "")
          and len(done["attempts"]) == 1 and swaps_of(done) == [])
    types = [e["type"] for e in events]
    check("BLOCKED 事件/审计/检查点收尾齐全",
          "executor_blocked" in types and "run_finished" in types
          and (task_dir / "audit.json").is_file()
          and json.loads((task_dir / "audit.json").read_text(
              encoding="utf-8")).get("blockCause")
          == "executor_unavailable"
          and (task_dir / "attempts" / "attempt_001"
               / "checkpoint.json").is_file())
    items = engine.needs_you_items(engine.tasks_root(cfg, path))
    mine = [it for it in items if it["task_id"] == task["id"]]
    check("Needs You 出现 executor_unavailable 条目",
          len(mine) == 1 and mine[0]["kind"] == "executor_unavailable"
          and any(a["id"] == "switch_employee"
                  for a in mine[0]["actions"]))
    # 老板配好替补后点「换执行员工」：决策应换 executor 工位而非监工
    cfg["roles"]["executor"]["fallback"] = ["exec-b"]
    res = engine.apply_decision(task_dir, "switch_employee", cfg)
    status = json.loads((task_dir / "status.json").read_text(
        encoding="utf-8"))
    check("Needs You 换人决策换的是执行工位并恢复 running",
          res.get("ok") is True
          and cfg["roles"]["executor"]["employeeId"] == "exec-b"
          and cfg["roles"]["supervisor"]["employeeId"] == "sup-main"
          and status["status"] == "running"
          and status.get("executorEmployeeId") == "exec-b")


def test_fail_no_swap(tmp):
    behavior = {"exec-a": {
        "report_status": "failed",
        "summary": "criterion 2 not met: output incomplete",
        "verdict": "FAIL",
    }}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "acceptance-fail", sup_behavior=behavior,
        exec_fallback=["exec-b"])
    check("验收 FAIL 无执行者故障证据绝不换执行者",
          done["status"] == "failed" and swaps_of(done) == []
          and len(done["attempts"]) == 1
          and not any(e["type"] == "executor_swapped" for e in events))

    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "reviewer-fail", exec_fallback=["exec-b"],
        reviewer_verdict="FAIL")
    check("Reviewer FAIL 绝不换执行者",
          done["status"] == "failed" and swaps_of(done) == []
          and done["executorEmployeeId"] == "exec-a")


def test_skip_unqualified_fallbacks(tmp):
    behavior = {"exec-a": {
        "report_status": "failed",
        "summary": "membership expired, quota gone",
        "verdict": "FAIL",
    }}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "skip-unqualified", sup_behavior=behavior,
        exec_fallback=["exec-api", "exec-off", "manual-1", "ghost",
                       "exec-b"])
    check("API/停用/manual/不存在替补跳过后选合格替补跑通",
          done["status"] == "completed"
          and [a["executor"] for a in done["attempts"]]
          == ["exec-a", "exec-b"]
          and len(swaps_of(done, "executor")) == 1)
    check("跳过不合格替补逐个 log",
          all(f"跳过不合格执行者候选 {cid}" in log_text
              for cid in ("exec-api", "exec-off", "manual-1", "ghost")))


def test_pre_run_swap(tmp):
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "pre-run-disabled", executor="exec-off",
        exec_fallback=["exec-b"])
    sw = swaps_of(done, "executor")
    check("开跑前执行者停用直接替补跑通（停用者从未上场）",
          done["status"] == "completed"
          and [a["executor"] for a in done["attempts"]] == ["exec-b"]
          and done["executorEmployeeId"] == "exec-b")
    check("开跑前替补 swap 记录与事件齐全",
          len(sw) == 1 and sw[0]["from"] == "exec-off"
          and sw[0]["to"] == "exec-b" and "开跑前不合格" in sw[0]["reason"]
          and any(e["type"] == "executor_swapped" for e in events))

    # API 型主执行者：整表校验本会拒绝保存，但手改配置/旧快照里
    # 可能出现；建任务前把工位指到 API 员工模拟该状态。
    def point_to_api(cfg):
        cfg["roles"]["executor"]["employeeId"] = "exec-api"

    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "pre-run-api", exec_fallback=["exec-b"], mutate=point_to_api)
    check("开跑前执行者为 API 型直接替补跑通",
          done["status"] == "completed"
          and [a["executor"] for a in done["attempts"]] == ["exec-b"]
          and swaps_of(done, "executor")[0]["from"] == "exec-api")

    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "pre-run-none", executor="exec-off",
        exec_fallback=["exec-api", "manual-1"])
    items = engine.needs_you_items(engine.tasks_root(cfg, path))
    check("开跑前无合格执行者直接 BLOCKED 且不跑 attempt",
          done["status"] == "blocked"
          and done.get("blockCause") == "executor_unavailable"
          and done.get("failureKind") == "external_unavailable"
          and done["attempts"] == []
          and (task_dir / "audit.json").is_file()
          and any(it["task_id"] == task["id"]
                  and it["kind"] == "executor_unavailable"
                  for it in items))


def test_timeout_swap(tmp):
    behavior = {"exec-a": {"dispatch_only": True, "sleep": 30}}
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "timeout-swap", sup_behavior=behavior,
        exec_fallback=["exec-b"], task_timeout_ms=2500)
    sw = swaps_of(done, "executor")
    check("派活无报告+监工超时换执行者后跑通",
          done["status"] == "completed"
          and done["attempts"][0]["timedOut"] is True
          and [a["executor"] for a in done["attempts"]]
          == ["exec-a", "exec-b"]
          and len(sw) == 1 and "挂死" in sw[0]["reason"])


def test_queue_exhausted(tmp):
    behavior = {
        "exec-a": {"report_status": "failed",
                   "summary": "quota exceeded", "verdict": "FAIL"},
        "exec-b": {"report_status": "failed",
                   "summary": "login expired", "verdict": "FAIL"},
        "exec-c": {"report_status": "failed",
                   "summary": "rate limit 429", "verdict": "FAIL"},
    }
    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "queue-exhausted", sup_behavior=behavior,
        exec_fallback=["exec-b", "exec-c"])
    sw = swaps_of(done, "executor")
    check("队列耗尽每位执行者只试一次后 BLOCKED 不循环",
          done["status"] == "blocked"
          and done.get("blockCause") == "executor_unavailable"
          and [a["executor"] for a in done["attempts"]]
          == ["exec-a", "exec-b", "exec-c"]
          and [(s["from"], s["to"]) for s in sw]
          == [("exec-a", "exec-b"), ("exec-b", "exec-c")])


def test_independence_warning(tmp):
    behavior = {"exec-a": {
        "report_status": "failed", "summary": "quota exceeded",
        "verdict": "FAIL",
    }}

    def extra(root):
        # dual 兼任监工与（替补）执行者：脚本是监工行为
        return [fake_employee(root, "dual", sup_body(behavior))]

    cfg, path, task, task_dir, done, events, log_text = run_scenario(
        tmp, "independence", sup_behavior=behavior, supervisor="dual",
        exec_fallback=["dual"], extra_employees=extra)
    sw = swaps_of(done, "executor")
    check("自动换人后与监工同人标注 independenceWarning 并 log 警告",
          done["status"] == "completed" and len(sw) == 1
          and "supervisor" in (sw[0].get("independenceWarning") or "")
          and "[executor] 警告" in log_text
          and any(e["type"] == "executor_swapped"
                  and e["data"].get("independenceWarning")
                  for e in events))


def main():
    saved = {k: os.environ.pop(k, None) for k in (
        "AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
        "AGENT_LOOP_CONFIG")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            test_units()
            test_quota_swap(tmp)
            test_login_swap_no_sup_swap(tmp)
            test_no_fallback_blocked(tmp)
            test_fail_no_swap(tmp)
            test_skip_unqualified_fallbacks(tmp)
            test_pre_run_swap(tmp)
            test_timeout_swap(tmp)
            test_queue_exhausted(tmp)
            test_independence_warning(tmp)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
