"""v3.4 任务强度分级引擎切片自测（intensity）。

覆盖：validate_intensity 合法/非法与未知键拒绝、estimate_intensity
规则分档确定性、recommend_employees 只建议不改 cfg 与 L3/L4
合格性、create_task 默认粗算/手动/校验失败无孤儿目录、
update_task_intensity 改级+审计/actual 不可伪造/旧任务补录、
employee_performance byLevel（含 ungraded 与 smallSample）、
旧 status 无 intensity 向后兼容。临时目录隔离，不碰真实
config/tasks、不跑任何真实员工。

运行：python test_intensity_v34.py
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

PASSED = []


def check(name, cond):
    PASSED.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    assert cond, name


def raises_value_error(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def emp(emp_id, emp_type="cli", enabled=True):
    entry = {"id": emp_id, "name": emp_id, "type": emp_type,
             "enabled": enabled, "command": "fake {prompt}",
             "stdinFile": "", "model": "m", "effort": "",
             "healthCheck": "", "expiryDate": "", "notes": ""}
    if emp_type == "api":
        entry["baseUrl"] = "https://example.invalid/v1"
        entry["apiKeyEnv"] = "FAKE_API_KEY"
    return entry


def make_cfg():
    return {
        "version": 1,
        "settings": {"healthTimeoutMs": 10000, "maxRounds": 2,
                     "taskTimeoutMs": 30000, "tasksDir": "tasks"},
        "employees": [
            emp("sup-cli"), emp("sup-api", "api"),
            emp("sup-off", enabled=False), emp("manual-1", "manual"),
            emp("exec-cli"), emp("exec-cli2"),
            emp("exec-api", "api"), emp("exec-off", enabled=False),
            emp("rev-cli"), emp("rev-cli2"),
            emp("rev-api", "api"), emp("rev-off", enabled=False),
        ],
        "roles": {
            "planner": {"label": "规划", "employeeId": "manual-1",
                        "fallback": []},
            "supervisor": {"label": "监工", "employeeId": "sup-cli",
                           "fallback": ["sup-api"]},
            "executor": {"label": "执行", "employeeId": "exec-cli",
                         "fallback": ["exec-cli2"]},
            "reviewer": {"label": "审查", "employeeId": "rev-cli",
                         "fallback": ["rev-cli2"]},
        },
    }


def save_and_load(tmp, cfg):
    path = Path(tmp) / "config.json"
    engine.save_config(cfg, path)
    return engine.load_config(path), path


def test_validate():
    cfg = make_cfg()
    out = engine.validate_intensity({"level": " l3 "})
    check("validate 最小输入补全结构",
          out["level"] == "L3" and out["reason"] == ""
          and out["dimensions"] == {d: 3 for d in
                                    engine.INTENSITY_DIMENSIONS}
          and out["recommendedEmployees"] == {
              "supervisor": None, "executor": None, "reviewer": None}
          and out["actualEmployees"] == out["recommendedEmployees"]
          and out["mismatchReason"] == "" and out["source"] == "manual"
          and engine._perf_parse_iso(out["updatedAt"]) is not None)
    full = {
        "level": "L4", "reason": "  跨模块高风险  ",
        "dimensions": {"reasoning": 5, "execution": 4,
                       "verification": 5, "risk": 5, "uncertainty": 2},
        "recommendedEmployees": {"supervisor": "sup-cli",
                                 "executor": "exec-cli",
                                 "reviewer": None},
        "actualEmployees": {"supervisor": "sup-api",
                            "executor": "exec-api",
                            "reviewer": "rev-off"},
        "mismatchReason": "强员工额度不足，先用现任",
        "source": "rule", "updatedAt": "2026-12-17T00:00:00Z",
    }
    snapshot = copy.deepcopy(full)
    out = engine.validate_intensity(full, cfg=cfg)
    check("validate 全字段规范化（strip/保留）",
          out["reason"] == "跨模块高风险"
          and out["dimensions"]["risk"] == 5
          and out["recommendedEmployees"]["reviewer"] is None
          and out["actualEmployees"]["executor"] == "exec-api"
          and out["source"] == "rule"
          and out["updatedAt"] == "2026-12-17T00:00:00Z")
    check("validate 不修改输入", full == snapshot)
    partial = engine.validate_intensity(
        {"level": "L2", "dimensions": {"risk": 4}})
    check("validate dimensions 缺项按 level 数字补",
          partial["dimensions"]["risk"] == 4
          and partial["dimensions"]["reasoning"] == 2)
    check("validate cfg=None 允许历史员工 id",
          engine.validate_intensity(
              {"level": "L1",
               "actualEmployees": {"supervisor": "gone-emp"}}
          )["actualEmployees"]["supervisor"] == "gone-emp")

    bad_cases = [
        ("非对象", "L1"),
        ("未知顶层键拒绝", {"level": "L1", "score": 9}),
        ("未知维度键拒绝",
         {"level": "L1", "dimensions": {"speed": 3}}),
        ("未知工位键拒绝",
         {"level": "L1", "actualEmployees": {"planner": "x"}}),
        ("level 缺失", {"reason": "x"}),
        ("level 非法值", {"level": "L5"}),
        ("level 非字符串", {"level": 3}),
        ("维度为 0", {"level": "L1", "dimensions": {"risk": 0}}),
        ("维度为 6", {"level": "L1", "dimensions": {"risk": 6}}),
        ("维度为 bool",
         {"level": "L1", "dimensions": {"risk": True}}),
        ("维度为 float",
         {"level": "L1", "dimensions": {"risk": 3.0}}),
        ("维度为字符串",
         {"level": "L1", "dimensions": {"risk": "3"}}),
        ("reason 超长",
         {"level": "L1",
          "reason": "x" * (engine.INTENSITY_REASON_MAX + 1)}),
        ("mismatchReason 超长",
         {"level": "L1",
          "mismatchReason": "x" * (engine.INTENSITY_MISMATCH_MAX + 1)}),
        ("reason 非字符串", {"level": "L1", "reason": 3}),
        ("source 非法", {"level": "L1", "source": "ai"}),
        ("updatedAt 非法", {"level": "L1", "updatedAt": "昨天"}),
        ("员工 id 为空串",
         {"level": "L1", "actualEmployees": {"executor": "  "}}),
        ("员工 id 非字符串",
         {"level": "L1", "actualEmployees": {"executor": 3}}),
    ]
    for name, data in bad_cases:
        check(f"validate 拒绝：{name}",
              raises_value_error(
                  lambda d=data: engine.validate_intensity(d)))
    check("validate cfg 给定时拒绝未知员工 id",
          raises_value_error(lambda: engine.validate_intensity(
              {"level": "L1",
               "recommendedEmployees": {"executor": "nobody"}},
              cfg=cfg)))


def test_estimate():
    tiny = engine.estimate_intensity(
        "把 README.md 里一个错别字改对", "- 错别字已改正")
    check("estimate 小任务 L1",
          tiny["level"] == "L1" and tiny["source"] == "rule"
          and set(tiny) == {"level", "reason", "dimensions", "source"}
          and all(1 <= v <= 5 for v in tiny["dimensions"].values()))
    check("estimate 确定性（同输入同输出）",
          engine.estimate_intensity(
              "把 README.md 里一个错别字改对", "- 错别字已改正")
          == tiny)
    check("estimate reason 说明依据且不超长",
          "规则粗算" in tiny["reason"] and "提及文件1个" in tiny["reason"]
          and len(tiny["reason"]) <= engine.INTENSITY_REASON_MAX)

    medium = engine.estimate_intensity(
        "修改 engine.py 中 create_task 函数，补一个字段，"
        "并跑 test_engine.py 验证",
        "- 字段已补\n- 测试通过\n- 无回归")
    check("estimate 单模块多文件小改 L2", medium["level"] == "L2")

    big = engine.estimate_intensity(
        "重构架构：改 engine.py、bridge.py、web-ui/index.html、"
        "test_engine.py 的状态机与调度",
        "- engine 改完\n- bridge 改完\n- UI 改完\n"
        "- 测试通过\n- 回归通过\n- 截图核对")
    check("estimate 多文件重构 L3",
          big["level"] == "L3"
          and big["dimensions"]["execution"] >= 4
          and "重构" in big["reason"])

    huge_brief = (
        "重构分布式架构状态机，删除旧数据，部署到生产环境，"
        "处理密钥与安全权限，调研未知方案的可行性，"
        "涉及 engine.py、bridge.py、app.py、memory.py、"
        "onboarding.py、web_app.py、config.json、README.md。") * 12
    huge_accept = "\n".join(
        f"- 第{i}项测试回归校验边界通过" for i in range(1, 13))
    huge = engine.estimate_intensity(huge_brief, huge_accept)
    check("estimate 高风险大任务 L4",
          huge["level"] == "L4" and huge["dimensions"]["risk"] == 5
          and "删除" in huge["reason"]
          and len(huge["reason"]) <= engine.INTENSITY_REASON_MAX)

    risky = engine.estimate_intensity("删除生产数据库并部署", "- 完成")
    check("estimate risk=5 保底 L3",
          risky["dimensions"]["risk"] == 5
          and risky["level"] in ("L3", "L4"))

    empty = engine.estimate_intensity("", "")
    check("estimate 空文本 L1 且不确定性偏高",
          empty["level"] == "L1"
          and empty["dimensions"]["uncertainty"] == 3)
    check("estimate None 输入按空文本",
          engine.estimate_intensity(None, None) == empty)

    one_item = engine.estimate_intensity(
        "改 engine.py 的一个函数并补测试", "- 测试通过")
    many_items = engine.estimate_intensity(
        "改 engine.py 的一个函数并补测试",
        "\n".join(f"- 验收项{i}" for i in range(8)))
    check("estimate 验收条数推高 verification",
          many_items["dimensions"]["verification"]
          > one_item["dimensions"]["verification"])


def test_recommend():
    cfg = make_cfg()
    check("recommend L1 用当前 roles",
          engine.recommend_employees(cfg, "L1") == {
              "supervisor": "sup-cli", "executor": "exec-cli",
              "reviewer": "rev-cli"})
    check("recommend L3 现任合格则保留现任",
          engine.recommend_employees(cfg, "L3") == {
              "supervisor": "sup-cli", "executor": "exec-cli",
              "reviewer": "rev-cli"})

    low = make_cfg()
    low["roles"]["supervisor"]["employeeId"] = "sup-off"
    low["roles"]["executor"]["employeeId"] = "exec-api"
    low["roles"]["reviewer"]["employeeId"] = "unknown-id"
    before = copy.deepcopy(low)
    check("recommend L2 现任原样（含停用/API/未知 id）",
          engine.recommend_employees(low, "L2") == {
              "supervisor": "sup-off", "executor": "exec-api",
              "reviewer": "unknown-id"})
    check("recommend 不修改 cfg", low == before)

    fb = make_cfg()
    fb["roles"]["supervisor"].update(
        {"employeeId": "manual-1",
         "fallback": ["sup-off", "sup-api"]})
    fb["roles"]["executor"].update(
        {"employeeId": "exec-api",
         "fallback": ["exec-off", "exec-cli2"]})
    fb["roles"]["reviewer"].update(
        {"employeeId": "rev-off",
         "fallback": ["rev-api", "rev-cli2"]})
    before = copy.deepcopy(fb)
    check("recommend L3 替补队列首个合格者"
          "（监工可 API，执行/审查须启用 CLI）",
          engine.recommend_employees(fb, "L3") == {
              "supervisor": "sup-api", "executor": "exec-cli2",
              "reviewer": "rev-cli2"})
    check("recommend L4 同样把关且不改 cfg",
          engine.recommend_employees(fb, "L4")["executor"]
          == "exec-cli2" and fb == before)

    none_cfg = make_cfg()
    none_cfg["roles"]["supervisor"].update(
        {"employeeId": "manual-1", "fallback": ["sup-off"]})
    none_cfg["roles"]["executor"].update(
        {"employeeId": "exec-api", "fallback": ["exec-off"]})
    none_cfg["roles"]["reviewer"].update(
        {"employeeId": "unknown-id", "fallback": []})
    check("recommend L4 无合格者记 None 不凑数",
          engine.recommend_employees(none_cfg, "L4") == {
              "supervisor": None, "executor": None, "reviewer": None})
    check("recommend 空 cfg 全 None",
          engine.recommend_employees({}, "L3") == {
              "supervisor": None, "executor": None, "reviewer": None}
          and engine.recommend_employees(None, "L1") == {
              "supervisor": None, "executor": None, "reviewer": None})
    check("recommend 非法 level 抛错",
          raises_value_error(
              lambda: engine.recommend_employees(cfg, "L9")))


def test_create(tmp):
    cfg, path = save_and_load(tmp, make_cfg())
    root = Path(tmp) / "tasks"

    status = engine.create_task(
        cfg, "改错别字", "把 README.md 里一个错别字改对",
        "- 错别字已改正", path)
    inten = status["intensity"]
    check("create 默认规则粗算写入 status",
          inten["level"] == "L1" and inten["source"] == "rule"
          and inten["mismatchReason"] == ""
          and inten["actualEmployees"] == {
              "supervisor": "sup-cli", "executor": "exec-cli",
              "reviewer": "rev-cli"}
          and inten["recommendedEmployees"]
          == inten["actualEmployees"])
    on_disk = json.loads(
        (root / status["id"] / "status.json").read_text(
            encoding="utf-8"))
    check("create intensity 落盘一致", on_disk["intensity"] == inten)
    events = engine.read_events(root / status["id"])
    created = [e for e in events if e["type"] == "task_created"]
    check("create task_created 事件带 intensity 摘要",
          len(created) == 1
          and created[0]["data"]["intensity"]["level"] == "L1"
          and created[0]["data"]["intensity"]["source"] == "rule"
          and created[0]["data"]["intensity"]["actualEmployees"]
          == inten["actualEmployees"]
          and created[0]["data"]["intensity"]["dimensions"]
          == inten["dimensions"])

    # 手动 L4 + 现任执行是 API：recommended 与 actual 不一致，
    # mismatchReason 保留手填说明；手填 recommended/actual 被
    # 系统计算覆盖（只校验，不定版）。
    cfg2 = make_cfg()
    cfg2["roles"]["executor"].update(
        {"employeeId": "exec-api", "fallback": ["exec-cli"]})
    sub_b = Path(tmp) / "b"
    sub_b.mkdir()
    cfg2, path2 = save_and_load(sub_b, cfg2)
    manual = engine.create_task(
        cfg2, "高风险任务", "brief", "acceptance", path2,
        intensity={
            "level": "L4", "reason": "老板手动定级",
            "dimensions": {"reasoning": 5, "execution": 5,
                           "verification": 5, "risk": 5,
                           "uncertainty": 3},
            "recommendedEmployees": {"supervisor": "sup-api"},
            "actualEmployees": {"supervisor": "sup-api"},
            "mismatchReason": "exec-cli 额度恢复后再换",
        })
    inten = manual["intensity"]
    check("create 手动定级 source=manual 且保留 reason/mismatch",
          inten["level"] == "L4" and inten["source"] == "manual"
          and inten["reason"] == "老板手动定级"
          and inten["mismatchReason"] == "exec-cli 额度恢复后再换")
    check("create recommended 按 level 算、actual 取快照 roles",
          inten["recommendedEmployees"] == {
              "supervisor": "sup-cli", "executor": "exec-cli",
              "reviewer": "rev-cli"}
          and inten["actualEmployees"] == {
              "supervisor": "sup-cli", "executor": "exec-api",
              "reviewer": "rev-cli"})

    # overrides 换人后 actual 跟快照走，全局 cfg 不变。
    before = copy.deepcopy(cfg)
    overridden = engine.create_task(
        cfg, "换人任务", "brief", "acceptance", path,
        overrides={"roles": {"executor": "exec-cli2"}},
        intensity={"level": "L2"})
    check("create actual 取 overrides 后的快照 roles",
          overridden["intensity"]["actualEmployees"]["executor"]
          == "exec-cli2" and cfg == before)

    # 传入 estimate 结果保留 source=rule。
    est = engine.estimate_intensity("改 README.md 错别字", "- 改好")
    ruled = engine.create_task(
        cfg, "规则任务", "改 README.md 错别字", "- 改好", path,
        intensity=est)
    check("create 传入 estimate 保留 source=rule",
          ruled["intensity"]["source"] == "rule"
          and ruled["intensity"]["level"] == est["level"])

    # 校验失败不留孤儿：已有 root 时目录数不变；新 root 不新建。
    before_dirs = sorted(p.name for p in root.iterdir())
    check("create 非法 intensity 抛错",
          raises_value_error(lambda: engine.create_task(
              cfg, "坏任务", "b", "a", path,
              intensity={"level": "L9"})))
    check("create 校验失败无孤儿目录",
          sorted(p.name for p in root.iterdir()) == before_dirs)
    fresh = Path(tmp) / "fresh"
    fresh.mkdir()
    check("create 未知员工 intensity 抛错",
          raises_value_error(lambda: engine.create_task(
              cfg, "坏任务2", "b", "a", fresh / "config.json",
              intensity={"level": "L1",
                         "actualEmployees": {"executor": "nobody"}})))
    check("create 校验失败连 tasks 根目录都不新建",
          not (fresh / "tasks").exists())
    return cfg, path, root


def test_update(tmp, cfg, path, root):
    # 现任执行换成 API 型配置下改级到 L3：recommended 重算。
    cfg_api = make_cfg()
    cfg_api["roles"]["executor"].update(
        {"employeeId": "exec-api", "fallback": ["exec-cli"]})
    sub = Path(tmp) / "upd"
    sub.mkdir()
    cfg_api, path_api = save_and_load(sub, cfg_api)
    root_api = sub / "tasks"
    status = engine.create_task(
        cfg_api, "待改级", "把 README.md 里一个错别字改对",
        "- 改好", path_api)
    task_id = status["id"]
    before_cfg = copy.deepcopy(cfg_api)
    updated = engine.update_task_intensity(
        cfg_api, task_id,
        {"level": "L3", "reason": "实际牵涉多模块",
         "dimensions": {"risk": 4},
         "mismatchReason": "执行现任是 API，先观察"},
        config_path=path_api)
    check("update 改级返回规范化 intensity",
          updated["level"] == "L3" and updated["source"] == "manual"
          and updated["reason"] == "实际牵涉多模块"
          and updated["dimensions"]["risk"] == 4
          and updated["dimensions"]["reasoning"]
          == status["intensity"]["dimensions"]["reasoning"]
          and updated["mismatchReason"] == "执行现任是 API，先观察")
    check("update recommended 按新 level 重算、actual 不变",
          updated["recommendedEmployees"]["executor"] == "exec-cli"
          and updated["actualEmployees"]["executor"] == "exec-api"
          and cfg_api == before_cfg)
    on_disk = json.loads(
        (root_api / task_id / "status.json").read_text(
            encoding="utf-8"))
    check("update 落盘一致", on_disk["intensity"] == updated)
    events = engine.read_events(root_api / task_id)
    audits = [e for e in events if e["type"] == "intensity_updated"]
    check("update 审计事件（旧/新 level、非补录、全量新值）",
          len(audits) == 1
          and audits[0]["data"]["oldLevel"] == "L1"
          and audits[0]["data"]["newLevel"] == "L3"
          and audits[0]["data"]["backfilled"] is False
          and audits[0]["data"]["intensity"] == updated)

    # actual 伪造：拒绝且不写盘、不发新审计事件。
    check("update 伪造 actualEmployees 拒绝",
          raises_value_error(lambda: engine.update_task_intensity(
              cfg_api, task_id,
              {"level": "L2",
               "actualEmployees": {"supervisor": "sup-api",
                                   "executor": "exec-cli",
                                   "reviewer": "rev-cli"}},
              config_path=path_api)))
    on_disk2 = json.loads(
        (root_api / task_id / "status.json").read_text(
            encoding="utf-8"))
    audits2 = [e for e in engine.read_events(root_api / task_id)
               if e["type"] == "intensity_updated"]
    check("update 伪造失败不写盘不发事件",
          on_disk2["intensity"] == updated and len(audits2) == 1)

    # 手填 recommended 只校验、定版重算；未知员工直接拒绝。
    again = engine.update_task_intensity(
        cfg_api, task_id,
        {"level": "L2",
         "recommendedEmployees": {"supervisor": "sup-api",
                                  "executor": "exec-cli2",
                                  "reviewer": "rev-cli2"}},
        config_path=path_api)
    check("update 手填 recommended 被重算覆盖",
          again["recommendedEmployees"] == {
              "supervisor": "sup-cli", "executor": "exec-api",
              "reviewer": "rev-cli"})
    check("update 手填 recommended 未知员工拒绝",
          raises_value_error(lambda: engine.update_task_intensity(
              cfg_api, task_id,
              {"recommendedEmployees": {"executor": "nobody"}},
              config_path=path_api)))
    check("update 非法 level 拒绝且不变",
          raises_value_error(lambda: engine.update_task_intensity(
              cfg_api, task_id, {"level": "L9"},
              config_path=path_api))
          and json.loads((root_api / task_id / "status.json")
                         .read_text(encoding="utf-8"))
          ["intensity"] == again)
    check("update 任务不存在抛错",
          raises_value_error(lambda: engine.update_task_intensity(
              cfg_api, "no-such-task", {"level": "L1"},
              config_path=path_api)))

    # 旧任务补录（无快照）：actual 取 status 三个 *EmployeeId。
    legacy_dir = root / "legacy-task"
    legacy_dir.mkdir(parents=True)
    legacy_status = {
        "id": "legacy-task", "title": "旧任务", "status": "completed",
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": "2026-12-01T00:00:00Z",
        "supervisorEmployeeId": "sup-cli",
        "executorEmployeeId": "exec-cli",
        "reviewerEmployeeId": None,
        "attempts": [], "swaps": [], "archived": False,
    }
    (legacy_dir / "status.json").write_text(
        json.dumps(legacy_status, ensure_ascii=False),
        encoding="utf-8")
    check("旧 status 无 intensity 归一化不报错",
          engine.normalize_status_dict(
              copy.deepcopy(legacy_status)) == legacy_status)
    check("补录缺 level 拒绝",
          raises_value_error(lambda: engine.update_task_intensity(
              cfg, "legacy-task", {"reason": "补一下"},
              config_path=path)))
    backfilled = engine.update_task_intensity(
        cfg, "legacy-task",
        {"level": "L2", "reason": "事后补录"},
        config_path=path)
    check("旧任务补录 actual 取 status 角色字段",
          backfilled["level"] == "L2"
          and backfilled["actualEmployees"] == {
              "supervisor": "sup-cli", "executor": "exec-cli",
              "reviewer": None}
          and backfilled["source"] == "manual")
    audits = [e for e in engine.read_events(legacy_dir)
              if e["type"] == "intensity_updated"]
    check("补录审计事件 backfilled=True、oldLevel=None",
          len(audits) == 1
          and audits[0]["data"]["backfilled"] is True
          and audits[0]["data"]["oldLevel"] is None)

    # 有快照的任务 intensity 被删后补录：actual 取快照 roles。
    snap_status = engine.create_task(
        cfg, "快照补录", "brief", "acceptance", path,
        overrides={"roles": {"executor": "exec-cli2"}})
    snap_dir = root / snap_status["id"]
    raw = json.loads((snap_dir / "status.json").read_text(
        encoding="utf-8"))
    del raw["intensity"]
    (snap_dir / "status.json").write_text(
        json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    refilled = engine.update_task_intensity(
        cfg, snap_status["id"], {"level": "L3"}, config_path=path)
    check("补录 actual 取任务配置快照 roles（含 overrides）",
          refilled["actualEmployees"]["executor"] == "exec-cli2")


def write_perf_task(root, name, status, events=None):
    task_dir = Path(root) / name
    task_dir.mkdir(parents=True)
    (task_dir / "status.json").write_text(
        json.dumps(status, ensure_ascii=False), encoding="utf-8")
    if events is not None:
        (task_dir / "events.jsonl").write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n"
                    for e in events), encoding="utf-8")
    return task_dir


def perf_status(task_id, status, level_marker, attempts=None):
    data = {"id": task_id, "title": task_id, "status": status,
            "createdAt": "2026-12-01T00:00:00Z",
            "updatedAt": "2026-12-01T00:00:00Z",
            "supervisorEmployeeId": "sup-cli",
            "executorEmployeeId": "exec-cli",
            "reviewerEmployeeId": "rev-cli",
            "attempts": attempts or [], "swaps": [],
            "archived": False}
    if level_marker != "missing":
        data["intensity"] = level_marker
    return data


def test_performance(tmp):
    root = Path(tmp) / "perf-tasks"
    root.mkdir()
    # L2 x5 completed：每任务 attempt 60s + review 10s = 70s。
    for i in range(5):
        write_perf_task(
            root, f"l2-{i}",
            perf_status(f"l2-{i}", "completed", {"level": "L2"},
                        attempts=[{"id": "attempt_1",
                                   "supervisor": "sup-cli",
                                   "executor": "exec-cli",
                                   "verdict": "pass"}]),
            events=[
                {"type": "attempt_finished", "attempt_id": "attempt_1",
                 "data": {"supervisor": "sup-cli",
                          "executor": "exec-cli",
                          "durationMs": 60000}},
                {"type": "review_finished", "attempt_id": "attempt_1",
                 "data": {"reviewer": "rev-cli", "verdict": "PASS",
                          "durationMs": 10000}},
            ])
    # L3：completed（attempt 起止兜底 120s）/ failed（事件 30s）
    # / blocked（无时长，不进成功率分母）。
    write_perf_task(
        root, "l3-done",
        perf_status("l3-done", "completed", {"level": "L3"},
                    attempts=[{"id": "attempt_1",
                               "supervisor": "sup-cli",
                               "executor": "exec-cli",
                               "verdict": "pass",
                               "startedAt": "2026-12-01T00:00:00Z",
                               "endedAt": "2026-12-01T00:02:00Z"}]),
        events=[])
    write_perf_task(
        root, "l3-fail",
        perf_status("l3-fail", "failed", {"level": "L3"},
                    attempts=[{"id": "attempt_1",
                               "supervisor": "sup-cli",
                               "executor": "exec-cli",
                               "verdict": "fail"}]),
        events=[{"type": "attempt_finished",
                 "attempt_id": "attempt_1",
                 "data": {"supervisor": "sup-cli",
                          "executor": "exec-cli",
                          "durationMs": 30000}}])
    write_perf_task(root, "l3-blocked",
                    perf_status("l3-blocked", "blocked",
                                {"level": "L3"}), events=[])
    # ungraded：无 intensity completed（review 时长 20s）/
    # intensity level 非法 idle / intensity 非对象 failed。
    write_perf_task(
        root, "old-done",
        perf_status("old-done", "completed", "missing"),
        events=[{"type": "review_finished",
                 "data": {"reviewer": "rev-cli", "verdict": "PASS",
                          "durationMs": 20000}}])
    write_perf_task(root, "old-idle",
                    perf_status("old-idle", "idle",
                                {"level": "L9"}), events=[])
    write_perf_task(root, "old-fail",
                    perf_status("old-fail", "failed", "junk"),
                    events=[])
    # 损坏 status 不进任何一档。
    broken = root / "broken"
    broken.mkdir()
    (broken / "status.json").write_text("{not json", encoding="utf-8")

    cfg = make_cfg()
    cfg["settings"]["tasksDir"] = str(root)
    result = engine.employee_performance(
        cfg, config_path=Path(tmp) / "config.json")
    by_level = result["byLevel"]
    check("byLevel 五档恒在且顺序固定",
          [b["level"] for b in by_level]
          == ["L1", "L2", "L3", "L4", "ungraded"])
    buckets = {b["level"]: b for b in by_level}
    check("byLevel L2 五完成：率 5/5、均时长 70s、非小样本",
          buckets["L2"] == {
              "level": "L2", "tasks": 5, "completed": 5, "failed": 0,
              "successRate": {"num": 5, "den": 5, "value": 1.0},
              "avgDurationSec": 70.0, "durationSamples": 5,
              "smallSample": False})
    check("byLevel L3：blocked 不进分母、时长兜底+事件均值 75s",
          buckets["L3"] == {
              "level": "L3", "tasks": 3, "completed": 1, "failed": 1,
              "successRate": {"num": 1, "den": 2, "value": 0.5},
              "avgDurationSec": 75.0, "durationSamples": 2,
              "smallSample": True})
    check("byLevel ungraded：旧/损坏 intensity 归此档",
          buckets["ungraded"] == {
              "level": "ungraded", "tasks": 3, "completed": 1,
              "failed": 1,
              "successRate": {"num": 1, "den": 2, "value": 0.5},
              "avgDurationSec": 20.0, "durationSamples": 1,
              "smallSample": True})
    check("byLevel 空档 L1/L4：率与均时长为 None、小样本",
          buckets["L1"]["tasks"] == 0
          and buckets["L1"]["successRate"]
          == {"num": 0, "den": 0, "value": None}
          and buckets["L1"]["avgDurationSec"] is None
          and buckets["L1"]["durationSamples"] == 0
          and buckets["L1"]["smallSample"] is True
          and buckets["L4"] == {**buckets["L1"], "level": "L4"})
    check("byLevel 任务数之和等于 totals.tasks（损坏跳过）",
          sum(b["tasks"] for b in by_level)
          == result["totals"]["tasks"] == 11
          and result["totals"]["corruptSkipped"] == 1)
    check("byLevel 不破坏现有字段",
          result["employees"]
          and all("byRisk" in e for e in result["employees"])
          and any("byLevel" in n and "ungraded" in n
                  for n in result["notes"]))

    empty_root = Path(tmp) / "perf-empty"
    empty_root.mkdir()
    cfg["settings"]["tasksDir"] = str(empty_root)
    empty = engine.employee_performance(
        cfg, config_path=Path(tmp) / "config.json")
    check("byLevel 空目录五档全零",
          len(empty["byLevel"]) == 5
          and all(b["tasks"] == 0 and b["smallSample"] is True
                  for b in empty["byLevel"]))


def main():
    saved = {k: os.environ.pop(k, None) for k in (
        "AGENT_LOOP_TASKS_DIR", "AGENT_LOOP_MEMORY_DIR",
        "AGENT_LOOP_CONFIG")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            test_validate()
            test_estimate()
            test_recommend()
            cfg, path, root = test_create(tmp)
            test_update(tmp, cfg, path, root)
            test_performance(tmp)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    print(f"\n全部通过：{len(PASSED)} 项")


if __name__ == "__main__":
    main()
