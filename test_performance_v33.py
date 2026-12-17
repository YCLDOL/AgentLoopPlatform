"""v3.3 绩效统计引擎切片自测（employee_performance 只读聚合）。

构造假 tasks 目录覆盖：多员工多角色、监工超时与时长兜底、审查返工、
Reviewer 超时换人（只有 swaps 记录）与双来源去重、缺 events/audit、
损坏 status、历史员工不在 cfg、零数据员工、byRisk 分档、率分母为 0
时为 None、排序与 smallSample、纯只读不写盘。临时目录隔离，不跑
任何真实员工、不耗额度。期望值均为手工核算。

运行：python test_performance_v33.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

PASSED = []
MISSING = object()


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def approx(value, expected):
    return value is not None and abs(value - expected) < 1e-9


def ev(event_type, data, attempt_id=None):
    return {"type": event_type, "timestamp": "2026-12-01T00:00:00Z",
            "attempt_id": attempt_id, "data": data}


def write_task(root, name, status, events=MISSING, audit=MISSING):
    """events/audit 传 MISSING 表示文件缺失，传 str 表示原文写入。"""
    task_dir = Path(root) / name
    task_dir.mkdir(parents=True)
    if isinstance(status, str):
        (task_dir / "status.json").write_text(status, encoding="utf-8")
    else:
        (task_dir / "status.json").write_text(
            json.dumps(status, ensure_ascii=False), encoding="utf-8")
    if events is not MISSING:
        text = events if isinstance(events, str) else "".join(
            json.dumps(e, ensure_ascii=False) + "\n" for e in events)
        (task_dir / "events.jsonl").write_text(text, encoding="utf-8")
    if audit is not MISSING:
        text = audit if isinstance(audit, str) else json.dumps(
            audit, ensure_ascii=False)
        (task_dir / "audit.json").write_text(text, encoding="utf-8")
    return task_dir


def base_status(task_id, status, created_at, **extra):
    data = {"id": task_id, "title": task_id, "status": status,
            "createdAt": created_at, "updatedAt": created_at,
            "supervisorEmployeeId": None, "executorEmployeeId": None,
            "reviewerEmployeeId": None, "reviewRounds": 0,
            "lastReviewVerdict": None, "attempts": [], "swaps": [],
            "archived": False}
    data.update(extra)
    return data


def attempt(attempt_id, supervisor, executor, verdict,
            timed_out=False, started="2026-12-01T00:00:00Z",
            ended="2026-12-01T00:01:00Z"):
    return {"id": attempt_id, "supervisor": supervisor,
            "executor": executor, "startedAt": started,
            "endedAt": ended, "code": 0, "verdict": verdict,
            "timedOut": timed_out, "command": "fake"}


def build_tasks(root):
    # t1 completed/low：监工 fail->pass，审查 NEEDS_REVISION 返工一轮
    # 后 pass->审查 PASS。sup-a 3 attempts，exec-a 参与 3 次，
    # rev-a 审查 2 次（1 返工 1 通过）。
    write_task(
        root, "t1",
        base_status(
            "t1", "completed", "2026-12-01T00:00:00Z",
            supervisorEmployeeId="sup-a", executorEmployeeId="exec-a",
            reviewerEmployeeId="rev-a", reviewRounds=2,
            lastReviewVerdict="PASS",
            attempts=[
                attempt("attempt_1", "sup-a", "exec-a", "fail"),
                attempt("attempt_2", "sup-a", "exec-a", "pass"),
                attempt("attempt_3", "sup-a", "exec-a", "pass"),
            ]),
        events=[
            ev("attempt_finished",
               {"supervisor": "sup-a", "executor": "exec-a", "code": 0,
                "timedOut": False, "verdict": "fail",
                "durationMs": 50000}, "attempt_1"),
            ev("attempt_finished",
               {"supervisor": "sup-a", "executor": "exec-a", "code": 0,
                "timedOut": False, "verdict": "pass",
                "durationMs": 30000}, "attempt_2"),
            ev("review_started",
               {"reviewer": "rev-a", "attemptId": "attempt_2",
                "reviewRound": 1}, "attempt_2"),
            ev("review_finished",
               {"reviewer": "rev-a", "attemptId": "attempt_2",
                "verdict": "NEEDS_REVISION", "code": 0,
                "timedOut": False, "durationMs": 10000,
                "reviewRound": 1}, "attempt_2"),
            ev("attempt_finished",
               {"supervisor": "sup-a", "executor": "exec-a", "code": 0,
                "timedOut": False, "verdict": "pass",
                "durationMs": 20000}, "attempt_3"),
            ev("review_started",
               {"reviewer": "rev-a", "attemptId": "attempt_3",
                "reviewRound": 2}, "attempt_3"),
            ev("review_finished",
               {"reviewer": "rev-a", "attemptId": "attempt_3",
                "verdict": "PASS", "code": 0, "timedOut": False,
                "durationMs": 8000, "reviewRound": 2}, "attempt_3"),
            ev("run_finished", {"verdict": "pass"}, "attempt_3"),
        ],
        audit={"riskLevel": "low", "attempts": 3, "reviewRounds": 2})

    # t2 failed/high：监工超时、verdict 缺失、无 attempt_finished 事件
    # （events 文件存在但为空），时长靠 endedAt-startedAt 兜底 120s。
    write_task(
        root, "t2",
        base_status(
            "t2", "failed", "2026-12-03T00:00:00Z",
            supervisorEmployeeId="sup-a", executorEmployeeId="exec-a",
            attempts=[attempt(
                "attempt_1", "sup-a", "exec-a", None, timed_out=True,
                started="2026-12-03T00:00:00Z",
                ended="2026-12-03T00:02:00Z")]),
        events=[],
        audit={"riskLevel": "high", "attempts": 1, "reviewRounds": 0})

    # t3 completed/缺 audit -> unknown：历史监工 old-sup、历史
    # Reviewer old-rev 超时换人（只有 review_started + swaps 超时
    # 记录，无 review_finished），rev-a 接替审查 PASS。
    write_task(
        root, "t3",
        base_status(
            "t3", "completed", "2026-12-02T00:00:00Z",
            supervisorEmployeeId="old-sup",
            executorEmployeeId="exec-a", reviewerEmployeeId="rev-a",
            reviewRounds=1, lastReviewVerdict="PASS",
            attempts=[attempt("attempt_1", "old-sup", "exec-a",
                              "pass")],
            swaps=[{"at": "2026-12-02T00:05:00Z", "role": "reviewer",
                    "from": "old-rev", "to": "rev-a",
                    "reason": "Reviewer 运行超时"}]),
        events=[
            ev("attempt_finished",
               {"supervisor": "old-sup", "executor": "exec-a",
                "code": 0, "timedOut": False, "verdict": "pass",
                "durationMs": 40000}, "attempt_1"),
            ev("review_started",
               {"reviewer": "old-rev", "attemptId": "attempt_1",
                "reviewRound": 1}, "attempt_1"),
            ev("review_started",
               {"reviewer": "rev-a", "attemptId": "attempt_1",
                "reviewRound": 1}, "attempt_1"),
            ev("review_finished",
               {"reviewer": "rev-a", "attemptId": "attempt_1",
                "verdict": "PASS", "code": 0, "timedOut": False,
                "durationMs": 6000, "reviewRound": 1}, "attempt_1"),
        ])

    # t4 blocked/缺 events、audit riskLevel=medium -> unknown：
    # 历史执行者 old-exec；rev-b 只在 status 里（无事件，调用不计，
    # 但算参与）；监工时长兜底 30s。
    write_task(
        root, "t4",
        base_status(
            "t4", "blocked", "2026-12-04T00:00:00Z",
            supervisorEmployeeId="sup-a",
            executorEmployeeId="old-exec",
            reviewerEmployeeId="rev-b",
            attempts=[attempt(
                "attempt_1", "sup-a", "old-exec", "pass",
                started="2026-12-04T00:00:00Z",
                ended="2026-12-04T00:00:30Z")]),
        audit={"riskLevel": "medium", "attempts": 1,
               "reviewRounds": 0})

    # t5 idle/low、t10 rejected/low：无参与者；rejected 计终态但
    # 落在 totals.other（不单列）。
    write_task(root, "t5",
               base_status("t5", "idle", "2026-12-05T00:00:00Z"),
               events=[], audit={"riskLevel": "low"})
    write_task(root, "t10",
               base_status("t10", "rejected", "2026-12-05T12:00:00Z"),
               events=[], audit={"riskLevel": "low"})

    # t6 interrupted/high：rev-b 审查 FAIL 且 review_finished 带
    # timedOut，swaps 又有一条同人超时记录 -> 超时只计 1（去重）。
    write_task(
        root, "t6",
        base_status(
            "t6", "interrupted", "2026-12-06T00:00:00Z",
            supervisorEmployeeId="sup-a", executorEmployeeId="exec-a",
            reviewerEmployeeId="rev-b", reviewRounds=1,
            lastReviewVerdict="FAIL",
            attempts=[attempt("attempt_1", "sup-a", "exec-a",
                              "pass")],
            swaps=[{"at": "2026-12-06T00:05:00Z", "role": "reviewer",
                    "from": "rev-b", "to": "rev-a",
                    "reason": "Reviewer 运行超时"}]),
        events=[
            ev("attempt_finished",
               {"supervisor": "sup-a", "executor": "exec-a", "code": 0,
                "timedOut": False, "verdict": "pass",
                "durationMs": 10000}, "attempt_1"),
            ev("review_started",
               {"reviewer": "rev-b", "attemptId": "attempt_1",
                "reviewRound": 1}, "attempt_1"),
            ev("review_finished",
               {"reviewer": "rev-b", "attemptId": "attempt_1",
                "verdict": "FAIL", "code": 0, "timedOut": True,
                "durationMs": 90000, "reviewRound": 1}, "attempt_1"),
        ],
        audit={"riskLevel": "high", "attempts": 1, "reviewRounds": 1})

    # t7 损坏 status：跳过并计 corruptSkipped。
    write_task(root, "t7", "{not json", events=[], audit={})
    # t8 无 status.json：不视为任务目录，不计数。
    (Path(root) / "t8").mkdir(parents=True)
    # 根目录散文件忽略。
    (Path(root) / "stray.txt").write_text("x", encoding="utf-8")

    # t9 字段类型全异常：未知状态、createdAt 不可解析、attempts/
    # swaps 结构损坏、audit 损坏、events 含非 dict 行。不得崩，
    # 不产生假员工，audit 损坏不计 missingAudit。
    write_task(
        root, "t9",
        base_status(
            "t9", "weird", "not-a-date",
            attempts=[{"supervisor": 123, "executor": None,
                       "verdict": "pass"}, "junk", 42],
            swaps="junk"),
        events='123\n{"type": "review_started", "data": "junk"}\n'
               '{"type": "review_finished", "data": '
               '{"reviewer": 123, "verdict": "PASS"}}\n',
        audit="{broken")


def snapshot_files(root):
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(Path(root).rglob("*")) if p.is_file()}


def run_tests(tmp):
    root = Path(tmp) / "tasks"
    root.mkdir()
    build_tasks(root)
    cfg = {
        "employees": [
            {"id": "sup-a", "name": "监工甲", "type": "cli",
             "enabled": True, "model": "m1"},
            {"id": "exec-a", "name": "执行甲", "type": "cli",
             "enabled": True, "model": ""},
            {"id": "rev-a", "name": "审查甲", "type": "cli",
             "enabled": True, "model": ""},
            {"id": "rev-b", "name": "审查乙", "type": "cli",
             "enabled": False, "model": ""},
            {"id": "zero-emp", "name": "零数据", "type": "api",
             "enabled": True, "model": ""},
        ],
        "settings": {"tasksDir": str(root)},
    }
    before = snapshot_files(root)
    result = engine.employee_performance(
        cfg, config_path=Path(tmp) / "config.json")
    check("纯只读：调用前后任务文件字节不变",
          snapshot_files(root) == before)
    check("结果可 JSON 序列化", bool(json.dumps(result)))
    check("generatedAt 为 ISO 时间",
          engine._perf_parse_iso(result["generatedAt"]) is not None)
    check("notes 说明口径（调用次数/token/participations）",
          any("token" in n for n in result["notes"])
          and any("participations" in n for n in result["notes"]))

    totals = result["totals"]
    check("totals 形状字段齐全",
          set(totals) == {"tasks", "terminalTasks", "completed",
                          "failed", "blocked", "interrupted", "other",
                          "corruptSkipped", "missingEvents",
                          "missingAudit", "firstTaskAt", "lastTaskAt"})
    check("totals 任务/终态/分状态计数",
          totals["tasks"] == 8 and totals["terminalTasks"] == 6
          and totals["completed"] == 2 and totals["failed"] == 1
          and totals["blocked"] == 1 and totals["interrupted"] == 1
          and totals["other"] == 3)
    check("totals 分状态之和等于 tasks",
          totals["completed"] + totals["failed"] + totals["blocked"]
          + totals["interrupted"] + totals["other"] == totals["tasks"])
    check("totals 损坏跳过/缺 events/缺 audit 计数",
          totals["corruptSkipped"] == 1
          and totals["missingEvents"] == 1
          and totals["missingAudit"] == 1)
    check("totals 首末任务时间（损坏 createdAt 忽略）",
          totals["firstTaskAt"] == "2026-12-01T00:00:00Z"
          and totals["lastTaskAt"] == "2026-12-06T00:00:00Z")

    by_id = {e["id"]: e for e in result["employees"]}
    check("员工全列：cfg 5 人 + 历史 3 人，异常 id 不产生假员工",
          set(by_id) == {"sup-a", "exec-a", "rev-a", "rev-b",
                         "zero-emp", "old-sup", "old-exec", "old-rev"})
    check("排序 calls 降序/participations 降序/id 升序",
          [e["id"] for e in result["employees"]] == [
              "sup-a", "rev-a", "old-rev", "old-sup", "rev-b",
              "exec-a", "old-exec", "zero-emp"])
    emp = by_id["sup-a"]
    check("员工形状字段齐全",
          set(emp) == {"id", "name", "type", "enabled", "inConfig",
                       "calls", "timeouts", "avgDurationMs",
                       "durationSamples", "smallSample", "supervisor",
                       "executor", "reviewer", "byRisk"}
          and set(emp["supervisor"]) == {
              "calls", "pass", "fail", "other", "timeouts",
              "successRate", "avgDurationMs", "durationSamples",
              "rework", "reviewedAttempts", "reworkRate"}
          and set(emp["executor"]) == {
              "participations", "tasks", "completedTasks",
              "terminalTasks", "taskSuccessRate", "rework",
              "reviewedAttempts", "reworkRate"}
          and set(emp["reviewer"]) == {
              "calls", "finished", "pass", "needsRevision",
              "otherVerdicts", "timeouts", "reworkRate",
              "avgDurationMs", "durationSamples"}
          and set(emp["byRisk"]) == {"low", "high", "unknown"}
          and all(set(v) == {"tasks", "completed", "attempts"}
                  for v in emp["byRisk"].values()))

    # sup-a：t1 三 attempt（fail/pass/pass）+ t2 超时 other
    # + t4 pass + t6 pass = 6 calls，pass4 fail1 other1；
    # 时长 50000+30000+20000+120000(兜底)+30000(兜底)+10000。
    check("sup-a 顶层 calls/timeouts/时长",
          emp["calls"] == 6 and emp["timeouts"] == 1
          and emp["durationSamples"] == 6
          and approx(emp["avgDurationMs"], 260000 / 6)
          and emp["smallSample"] is False
          and emp["inConfig"] is True and emp["name"] == "监工甲")
    sup = emp["supervisor"]
    check("sup-a supervisor 成败/成功率/超时",
          sup["calls"] == 6 and sup["pass"] == 4 and sup["fail"] == 1
          and sup["other"] == 1 and sup["timeouts"] == 1
          and approx(sup["successRate"], 4 / 5))
    check("sup-a supervisor 返工（被审 3 次、返工 1 次）",
          sup["reviewedAttempts"] == 3 and sup["rework"] == 1
          and approx(sup["reworkRate"], 1 / 3))
    check("sup-a byRisk 分档（attempts 只算监工）",
          emp["byRisk"]["low"] == {"tasks": 1, "completed": 1,
                                   "attempts": 3}
          and emp["byRisk"]["high"] == {"tasks": 2, "completed": 0,
                                        "attempts": 2}
          and emp["byRisk"]["unknown"] == {"tasks": 1,
                                           "completed": 0,
                                           "attempts": 1})

    # exec-a：参与 t1x3/t2/t3/t6 共 6 次、4 个任务，完成 2、终态 4；
    # 被审 4 次（t1 两轮+t3+t6）返工 1 次；非直接调用 calls=0。
    emp = by_id["exec-a"]
    check("exec-a 非直接调用：calls=0、participations=6",
          emp["calls"] == 0
          and emp["executor"]["participations"] == 6
          and emp["avgDurationMs"] is None
          and emp["durationSamples"] == 0
          and emp["smallSample"] is False)
    exe = emp["executor"]
    check("exec-a 任务完成/终态/成功率/返工",
          exe["tasks"] == 4 and exe["completedTasks"] == 2
          and exe["terminalTasks"] == 4
          and approx(exe["taskSuccessRate"], 0.5)
          and exe["reviewedAttempts"] == 4 and exe["rework"] == 1
          and approx(exe["reworkRate"], 0.25))
    check("exec-a byRisk 分档（attempts 为 0）",
          emp["byRisk"]["low"] == {"tasks": 1, "completed": 1,
                                   "attempts": 0}
          and emp["byRisk"]["high"] == {"tasks": 2, "completed": 0,
                                        "attempts": 0}
          and emp["byRisk"]["unknown"] == {"tasks": 1,
                                           "completed": 1,
                                           "attempts": 0})

    # rev-a：t1 两轮（NEEDS_REVISION+PASS）+ t3 接替 PASS。
    emp = by_id["rev-a"]
    rev = emp["reviewer"]
    check("rev-a reviewer 调用/结论/返工率/时长",
          emp["calls"] == 3 and rev["calls"] == 3
          and rev["finished"] == 3 and rev["pass"] == 2
          and rev["needsRevision"] == 1 and rev["otherVerdicts"] == 0
          and rev["timeouts"] == 0
          and approx(rev["reworkRate"], 1 / 3)
          and rev["durationSamples"] == 3
          and approx(rev["avgDurationMs"], 8000)
          and emp["smallSample"] is True)
    check("rev-a byRisk（low+unknown 各 1 个完成任务）",
          emp["byRisk"]["low"] == {"tasks": 1, "completed": 1,
                                   "attempts": 0}
          and emp["byRisk"]["unknown"] == {"tasks": 1,
                                           "completed": 1,
                                           "attempts": 0}
          and emp["byRisk"]["high"]["tasks"] == 0)

    # rev-b：t4 只有 status 参与（缺 events 调用不计）+ t6 审查
    # FAIL 超时且 swaps 双记去重为 1；cfg 停用状态保留。
    emp = by_id["rev-b"]
    rev = emp["reviewer"]
    check("rev-b 超时双来源去重只计 1、FAIL 计 otherVerdicts",
          emp["calls"] == 1 and rev["finished"] == 1
          and rev["pass"] == 0 and rev["needsRevision"] == 0
          and rev["otherVerdicts"] == 1 and rev["timeouts"] == 1
          and emp["timeouts"] == 1 and rev["reworkRate"] == 0.0
          and approx(rev["avgDurationMs"], 90000)
          and emp["enabled"] is False and emp["inConfig"] is True)
    check("rev-b byRisk 含缺 events 的 status 参与任务",
          emp["byRisk"]["unknown"]["tasks"] == 1
          and emp["byRisk"]["high"]["tasks"] == 1)

    # 历史员工：不在 cfg，name=id，type/enabled 为 None。
    emp = by_id["old-rev"]
    check("old-rev 超时换人靠 swaps 补记、finished=0 返工率 None",
          emp["inConfig"] is False and emp["name"] == "old-rev"
          and emp["type"] is None and emp["enabled"] is None
          and emp["calls"] == 1 and emp["timeouts"] == 1
          and emp["reviewer"]["finished"] == 0
          and emp["reviewer"]["reworkRate"] is None
          and emp["avgDurationMs"] is None
          and emp["smallSample"] is True)
    emp = by_id["old-sup"]
    check("old-sup 历史监工统计与 unknown 分档",
          emp["inConfig"] is False and emp["calls"] == 1
          and emp["supervisor"]["pass"] == 1
          and emp["supervisor"]["successRate"] == 1.0
          and emp["supervisor"]["reviewedAttempts"] == 1
          and emp["supervisor"]["reworkRate"] == 0.0
          and approx(emp["avgDurationMs"], 40000)
          and emp["byRisk"]["unknown"] == {"tasks": 1,
                                           "completed": 1,
                                           "attempts": 1})
    emp = by_id["old-exec"]
    check("old-exec 历史执行者：blocked 计终态、成功率 0",
          emp["inConfig"] is False and emp["calls"] == 0
          and emp["executor"]["participations"] == 1
          and emp["executor"]["tasks"] == 1
          and emp["executor"]["completedTasks"] == 0
          and emp["executor"]["terminalTasks"] == 1
          and emp["executor"]["taskSuccessRate"] == 0.0
          and emp["executor"]["reworkRate"] is None)

    # 零数据员工：全列、率全 None、小样本。
    emp = by_id["zero-emp"]
    check("zero-emp 零数据全列且率均为 None",
          emp["inConfig"] is True and emp["type"] == "api"
          and emp["calls"] == 0 and emp["timeouts"] == 0
          and emp["avgDurationMs"] is None
          and emp["smallSample"] is True
          and emp["supervisor"]["successRate"] is None
          and emp["supervisor"]["reworkRate"] is None
          and emp["executor"]["taskSuccessRate"] is None
          and emp["reviewer"]["reworkRate"] is None
          and all(v == {"tasks": 0, "completed": 0, "attempts": 0}
                  for v in emp["byRisk"].values()))

    # 空目录 / cfg 异常 / 重复 id 防御。
    empty_root = Path(tmp) / "empty"
    empty_root.mkdir()
    result = engine.employee_performance(
        {"employees": [{"id": "dup"}, {"id": "dup", "name": "第二"},
                       {"name": "无id"}, "junk"],
         "settings": {"tasksDir": str(empty_root)}},
        config_path=Path(tmp) / "config.json")
    check("空任务目录零数据、重复 id 取先出现者、无 id 跳过",
          result["totals"]["tasks"] == 0
          and result["totals"]["firstTaskAt"] is None
          and result["totals"]["lastTaskAt"] is None
          and [e["id"] for e in result["employees"]] == ["dup"]
          and result["employees"][0]["name"] == "dup"
          and result["employees"][0]["type"] is None
          and result["employees"][0]["enabled"] is None)
    result = engine.employee_performance(
        None, config_path=Path(tmp) / "nowhere" / "config.json")
    check("cfg 为 None 且任务目录不存在时返回零数据形状",
          result["totals"]["tasks"] == 0 and result["employees"] == [])


def main():
    saved = {k: os.environ.pop(k, None) for k in (
        "AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
        "AGENT_LOOP_CONFIG")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            run_tests(tmp)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
