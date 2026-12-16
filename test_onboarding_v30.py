"""onboarding.py 自测（v3.0 切片 B）：临时目录隔离，不耗任何额度。

运行：python test_onboarding_v30.py
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402
import onboarding  # noqa: E402

PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def ready(emp_id, installed, logged_in, headless, emp_type="cli"):
    return {
        "id": emp_id, "name": emp_id, "type": emp_type,
        "installed": installed, "loggedIn": logged_in,
        "headlessOk": headless, "fullTaskOk": False,
        "stage": "headless_ok" if headless else "installed",
        "detail": "test",
    }


def steps_by_id(state):
    return {s["id"]: s for s in state["steps"]}


def main():
    # 隔离：tasks/memory/config 一律落临时目录，不碰真实数据
    saved_env = {}
    for key in ("AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
                "AGENT_LOOP_CONFIG"):
        saved_env[key] = os.environ.pop(key, None)
    try:
        run_tests()
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    failed = [n for n, ok in PASSED if not ok]
    print(f"\n{len(PASSED) - len(failed)}/{len(PASSED)} 通过")
    sys.exit(1 if failed else 0)


def run_tests():
    # 1. install_guides 结构
    guides = onboarding.install_guides()
    check("guides 覆盖 agy 与 codebuddy",
          [g["employeeId"] for g in guides] == ["agy", "codebuddy"])
    check("guides 字段结构完整",
          all(set(g) == {"employeeId", "name", "install", "login",
                         "verify", "notes"}
              and g["name"] and g["notes"]
              and isinstance(g["install"], list) and g["install"]
              and isinstance(g["login"], list) and g["login"]
              and all(isinstance(s, str) and s for s in g["install"])
              and all(isinstance(s, str) and s for s in g["login"])
              for g in guides))
    by_id = {g["employeeId"]: g for g in guides}
    check("guides 验证命令与默认配置健康检查一致",
          by_id["agy"]["verify"] == "agy login --status"
          and by_id["codebuddy"]["verify"] == "codebuddy --version")
    check("guides 不编造下载链接",
          "http" not in json.dumps(guides, ensure_ascii=False)
          and all("官网" in " ".join(g["install"]) for g in guides))
    guides[0]["install"].append("mutated")
    check("guides 返回深拷贝",
          "mutated" not in onboarding.install_guides()[0]["install"])

    with tempfile.TemporaryDirectory() as tmp:
        config_path = Path(tmp) / "config.json"
        cfg = engine.load_config(config_path)
        check("临时配置默认角色 agy/codebuddy",
              cfg["roles"]["supervisor"]["employeeId"] == "agy"
              and cfg["roles"]["executor"]["employeeId"] == "codebuddy"
              and cfg["roles"]["reviewer"]["employeeId"] == "agy")

        # 2. onboarding_state 步骤推进
        state = onboarding.onboarding_state(cfg, [], {})
        s = steps_by_id(state)
        check("无员工：install todo、login/headless/complete blocked",
              s["install"]["state"] == "todo"
              and s["login"]["state"] == "blocked"
              and s["headless"]["state"] == "blocked"
              and s["complete"]["state"] == "blocked")
        check("无员工：sample 仍可跑 Mock（todo）",
              s["sample"]["state"] == "todo")
        check("无员工：overall 0%、next=install",
              state["overall"] == {"doneCount": 0, "totalCount": 5,
                                    "percent": 0, "complete": False}
              and state["nextStepId"] == "install"
              and state["nextStep"]["id"] == "install")
        check("步骤字段结构完整",
              [x["id"] for x in state["steps"]]
              == ["install", "login", "headless", "sample", "complete"]
              and all(set(x) == {"id", "title", "state", "detail", "action"}
                      and x["title"] and x["detail"]
                      and x["state"] in ("done", "todo", "blocked")
                      for x in state["steps"]))

        state = onboarding.onboarding_state(
            cfg,
            [ready("manual", True, True, False, "manual"),
             ready("openai-compat", True, True, True, "api")],
            {})
        check("manual/API 就绪不算 CLI 员工就绪",
              steps_by_id(state)["install"]["state"] == "todo"
              and state["overall"]["doneCount"] == 0)

        state = onboarding.onboarding_state(
            cfg, [ready("agy", True, False, False)], {})
        s = steps_by_id(state)
        check("已安装未登录：install done、login todo、headless blocked",
              s["install"]["state"] == "done"
              and s["login"]["state"] == "todo"
              and s["headless"]["state"] == "blocked"
              and state["nextStepId"] == "login"
              and state["overall"]["percent"] == 20)

        state = onboarding.onboarding_state(
            cfg, [ready("agy", True, None, False)], {})
        s = steps_by_id(state)
        check("登录未知（loggedIn=None）：login todo 且说明未知",
              s["login"]["state"] == "todo"
              and "未知" in s["login"]["detail"]
              and state["nextStepId"] == "login")

        ready_all = [ready("agy", True, True, True),
                     ready("codebuddy", True, True, True)]
        state = onboarding.onboarding_state(cfg, ready_all, {})
        s = steps_by_id(state)
        check("headless 通过未跑示例：前三 done、sample todo、60%",
              s["install"]["state"] == "done"
              and s["login"]["state"] == "done"
              and s["headless"]["state"] == "done"
              and s["sample"]["state"] == "todo"
              and s["complete"]["state"] == "blocked"
              and state["overall"]["percent"] == 60
              and state["nextStepId"] == "sample")

        state = onboarding.onboarding_state(
            cfg, ready_all, {"onboardingSampleDone": True})
        check("全部达成：五步 done、100%、无下一步",
              all(x["state"] == "done" for x in state["steps"])
              and state["overall"]["percent"] == 100
              and state["overall"]["complete"] is True
              and state["nextStep"] is None
              and state["nextStepId"] is None)

        state = onboarding.onboarding_state(
            cfg, [], {"onboardingSampleDone": True})
        s = steps_by_id(state)
        check("先跑 Mock 示例：sample done 但 complete blocked、next=install",
              s["sample"]["state"] == "done"
              and s["complete"]["state"] == "blocked"
              and state["nextStepId"] == "install"
              and state["overall"]["percent"] == 20)

        cfg_marked = copy.deepcopy(cfg)
        cfg_marked["settings"]["onboardingSampleDone"] = True
        state = onboarding.onboarding_state(cfg_marked, ready_all)
        check("settings=None 时回退 cfg.settings",
              state["overall"]["complete"] is True)
        state = onboarding.onboarding_state(cfg_marked, ready_all, {})
        check("显式 settings 优先于 cfg.settings",
              steps_by_id(state)["sample"]["state"] == "todo")

        # 3. Mock 示例真跑通闭环
        cfg_before = copy.deepcopy(cfg)
        config_bytes_before = config_path.read_bytes()
        res = onboarding.create_sample_task(cfg, config_path, "mock")
        check("mock 返回 ok/taskId/mode/warning=None",
              res["ok"] is True and res["taskId"] and res["mode"] == "mock"
              and res["warning"] is None and res["error"] is None)
        check("mock 状态 completed", res["status"] == "completed")
        task = engine.get_task(cfg, res["taskId"], config_path)
        task_dir = Path(task["dir"])
        check("mock 任务标题标明示例任务（Mock 演示）",
              task["status"]["title"] == "示例任务（Mock 演示）")
        hello = task_dir / "hello.txt"
        check("mock 产物 hello.txt 存在且内容正确",
              hello.is_file()
              and "Hello, AgentLoopPlatform"
              in hello.read_text(encoding="utf-8"))
        check("mock 闭环证据：dispatch/report/review 齐全",
              list((task_dir / "executor").glob("dispatch-*.json"))
              and list((task_dir / "executor").glob("report-*.json"))
              and json.loads((task_dir / "review.json")
                             .read_text(encoding="utf-8"))["verdict"]
              == "PASS")
        attempts = task["status"].get("attempts") or []
        check("mock 角色为假员工（监工/执行/审查）",
              len(attempts) == 1
              and attempts[0]["supervisor"] == "mock-supervisor"
              and attempts[0]["executor"] == "mock-executor"
              and task["status"].get("reviewerEmployeeId")
              == "mock-reviewer"
              and task["status"].get("lastReviewVerdict") == "PASS")
        snapshot = json.loads(
            (task_dir / "task_config_snapshot.json")
            .read_text(encoding="utf-8"))["config"]
        snap_ids = [e["id"] for e in snapshot["employees"]]
        check("mock 快照只有 manual/fake，无真实员工",
              snap_ids == ["manual", "mock-supervisor", "mock-executor",
                           "mock-reviewer"]
              and "agy" not in snap_ids and "codebuddy" not in snap_ids)
        check("mock 快照员工命令通过 engine 占位符校验",
              all(engine.validate_employee_config(e)
                  for e in snapshot["employees"]))
        check("mock brief/acceptance 无高风险信号",
              engine.scan_brief_risk(task["brief"],
                                     task["acceptance"])["level"] == "low")
        check("mock 不修改全局 cfg 与 config 文件",
              cfg == cfg_before
              and config_path.read_bytes() == config_bytes_before)
        # 路径比较大小写不敏感：runner 上 D:\a\... 与 tmp 盘符/大小写可不一致
        check("mock 任务落在临时 tasks 根目录",
              os.path.normcase(str(Path(task_dir).resolve())).startswith(
                  os.path.normcase(str(Path(tmp).resolve()))))

        # 4. mark_sample_done
        settings = onboarding.mark_sample_done(cfg)
        check("mark_sample_done 返回标记后的 settings",
              settings["onboardingSampleDone"] is True
              and settings.get("onboardingSampleDoneAt")
              and settings["tasksDir"] == cfg["settings"]["tasksDir"])
        check("mark_sample_done 不改传入 cfg、不写文件",
              "onboardingSampleDone" not in cfg["settings"]
              and config_path.read_bytes() == config_bytes_before)
        state = onboarding.onboarding_state(cfg, ready_all, settings)
        check("标记后引导可完成", state["overall"]["complete"] is True)
        cfg_done = copy.deepcopy(cfg)
        cfg_done["settings"] = settings
        again = onboarding.mark_sample_done(cfg_done)
        check("重复标记保留首次时间",
              again["onboardingSampleDoneAt"]
              == settings["onboardingSampleDoneAt"])

        # 5. Real 示例：带 warning、未运行
        res = onboarding.create_sample_task(cfg, config_path, "real")
        check("real 返回 ok/taskId/mode",
              res["ok"] is True and res["taskId"]
              and res["mode"] == "real" and res["error"] is None)
        check("real 带额度警告（agy/CodeBuddy/未自动运行）",
              res["warning"] and "agy" in res["warning"]
              and "CodeBuddy" in res["warning"]
              and "额度" in res["warning"]
              and "未自动运行" in res["warning"])
        task = engine.get_task(cfg, res["taskId"], config_path)
        task_dir = Path(task["dir"])
        check("real 未自动运行：idle、无 attempts、无产物",
              res["status"] == "idle"
              and task["status"]["status"] == "idle"
              and task["status"].get("attempts") == []
              and not (task_dir / "hello.txt").exists()
              and not (task_dir / "supervisor-prompt.txt").exists())
        snapshot = json.loads(
            (task_dir / "task_config_snapshot.json")
            .read_text(encoding="utf-8"))["config"]
        check("real 快照用当前全局角色配置",
              snapshot["roles"]["supervisor"]["employeeId"] == "agy"
              and snapshot["roles"]["executor"]["employeeId"]
              == "codebuddy"
              and snapshot["roles"]["reviewer"]["employeeId"] == "agy")
        check("real brief/acceptance 无高风险信号",
              engine.scan_brief_risk(task["brief"],
                                     task["acceptance"])["level"] == "low")
        check("real 不修改全局 cfg", cfg == cfg_before)

        # 6. 异常路径
        broken = copy.deepcopy(cfg)
        broken["employees"] = [e for e in broken["employees"]
                               if e["id"] != "codebuddy"]
        before = len(engine.list_tasks(cfg, config_path))
        res = onboarding.create_sample_task(broken, config_path, "real")
        check("real 执行员工缺失：ok=False、带 warning、不建孤儿任务",
              res["ok"] is False and res["taskId"] is None
              and res["warning"] and "codebuddy" in res["error"]
              and len(engine.list_tasks(cfg, config_path)) == before)
        try:
            onboarding.create_sample_task(cfg, config_path, "bogus")
            raised = False
        except ValueError:
            raised = True
        check("非法 mode 抛 ValueError", raised)


if __name__ == "__main__":
    main()
